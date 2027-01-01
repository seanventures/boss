#!/usr/bin/env bash
# Windows (Git Bash with Docker Desktop): the host shims. No-op elsewhere. scripts/install/windows/env.sh
case "$(uname -s 2>/dev/null)" in MINGW*|MSYS*|CYGWIN*|Windows)
  _bw_env="$(dirname "${BASH_SOURCE[0]:-$0}")/scripts/install/windows/env.sh"; [ ! -f "$_bw_env" ] || . "$_bw_env"; unset _bw_env ;; esac
# =============================================================================
# BOSS Community — one-line installer
#
#   The release bootstrap (scripts/install/bootstrap.sh) finds the newest release and runs
#   this file from it. See docs/community/QUICKSTART.md.
#
# Checks the machine, installs what it can, picks defaults (~/boss, the database
# secret store, Mission Control on), starts Postgres + API + worker, seeds the
# project, verifies health, finds model keys and subscriptions already on this
# machine, and installs the `boss` command. No BOSS Cloud required.
# =============================================================================
set -euo pipefail
umask 077

BOSS_INSTALL_VERSION="1.2.0"
# An explicit URL still clones that remote (tests and the published one-liner).
# Unset means: if this script is already inside a BOSS checkout, install that
# tree. Do not require the unpublished GitHub repository.
REPO_URL_EXPLICIT=0
if [[ -n "${BOSS_REPO_URL:-}" ]]; then
  REPO_URL_EXPLICIT=1
fi
REF_EXPLICIT=0
if [[ -n "${BOSS_REPO_REF:-}" ]]; then
  REF_EXPLICIT=1
fi
BOSS_REPO_URL="${BOSS_REPO_URL:-https://github.com/seanventures/boss.git}"
# Unset is resolved after the flags: the ref this install recorded last time, else the
# newest published release. main is the last resort, never a silent default on a rerun.
BOSS_REPO_REF="${BOSS_REPO_REF:-}"
# Where the chosen ref came from: explicit, remembered, release, local, or default.
REF_SOURCE=""
[[ "$REF_EXPLICIT" -eq 0 ]] || REF_SOURCE="explicit"
RELEASE_STATE_NAME=".boss-release"

# ---- UI --------------------------------------------------------------------
if [[ -t 1 ]]; then
  BOLD='\033[1m'; DIM='\033[2m'; NC='\033[0m'
  CYAN='\033[38;2;46;197;197m'; BLUE='\033[38;2;47;111;224m'
  GREEN='\033[38;2;125;255;168m'; AMBER='\033[38;2;255;210;122m'
  RED='\033[38;2;255;120;120m'; MUTED='\033[38;2;100;118;154m'
else
  BOLD=''; DIM=''; NC=''; CYAN=''; BLUE=''; GREEN=''; AMBER=''; RED=''; MUTED=''
fi

ui_banner() {
  echo ""
  echo -e "${CYAN}${BOLD}"
  cat <<'BANNER'
  ____   ____   _____ _____
 |  _ \ / __ \ / ____/ ____|
 | |_) | |  | | (___| (___
 |  _ <| |  | |\___ \\___ \
 | |_) | |__| |____) |___) |
 |____/ \____/|_____/_____/

  Community Edition — governed AI work, self-hosted
BANNER
  echo -e "${NC}${MUTED}  one-line installer v${BOSS_INSTALL_VERSION}${NC}"
  echo ""
}
CURRENT_STEP=""
ui_step()  { CURRENT_STEP="$*"; echo -e "${CYAN}${BOLD}==>${NC}${BOLD} $*${NC}"; }
ui_ok()    { echo -e "  ${GREEN}✓${NC} $*"; }
ui_warn()  { echo -e "  ${AMBER}!${NC} $*"; }
ui_err()   { echo -e "  ${RED}✗${NC} $*" >&2; }
ui_info()  { echo -e "  ${MUTED}•${NC} $*"; }
die()      { ui_err "$*"; exit 1; }

# stdout is the normalized origin. stderr is one reason, and the status is the script's.
normalize_console_origin() {
  if [[ ! -f "$CONSOLE_ORIGIN_PY" ]]; then
    echo "scripts/install/console_origin.py is missing" >&2
    return 1
  fi
  python3 "$CONSOLE_ORIGIN_PY" "$1"
}

# stdout is the address Compose can publish. Hostnames and blanks are rejected.
# IPv6 is wrapped in brackets so the host:port:container mapping stays unambiguous.
normalize_api_bind() {
  python3 -c '
import ipaddress, sys
raw = sys.argv[1].strip()
if not raw:
    sys.stderr.write("API bind must be 127.0.0.1, 0.0.0.0, or a single IPv4 or IPv6 address\n")
    raise SystemExit(2)
text = raw
if text.startswith("[") and text.endswith("]") and ":" in text[1:-1]:
    text = text[1:-1]
try:
    parsed = ipaddress.ip_address(text)
except ValueError:
    sys.stderr.write("API bind must be 127.0.0.1, 0.0.0.0, or a single IPv4 or IPv6 address\n")
    raise SystemExit(2)
if isinstance(parsed, ipaddress.IPv6Address):
    sys.stdout.write("[%s]\n" % parsed)
else:
    sys.stdout.write("%s\n" % parsed)
' "$1"
}

# Where a client on this machine opens the API. Publishing 0.0.0.0 still answers
# on loopback. A specific address does not.
local_api_url() {
  local bind="$1" port="$2"
  case "$bind" in
    ""|127.0.0.1|0.0.0.0)
      printf 'http://127.0.0.1:%s\n' "$port" ;;
    \[*)
      printf 'http://%s:%s\n' "$bind" "$port" ;;
    *:*)
      printf 'http://[%s]:%s\n' "$bind" "$port" ;;
    *)
      printf 'http://%s:%s\n' "$bind" "$port" ;;
  esac
}

# ---- defaults / flags ------------------------------------------------------
INSTALL_DIR="${BOSS_INSTALL_DIR:-$HOME/boss}"
BACKUP_DIR=""
WITH_WEB=1
WEB_EXPLICIT=0
# THE LOCAL TEST INBOX (Mailpit) is OFF unless the operator asks: --with-mailpit, or
# BOSS_EMAIL_DEV_INBOX=1 in the environment. Every install brings its own mail service (EMAIL.md).
WITH_MAILPIT="${BOSS_EMAIL_DEV_INBOX:-0}"
case "$WITH_MAILPIT" in 1|true|yes|on) WITH_MAILPIT=1 ;; *) WITH_MAILPIT=0 ;; esac
MAILPIT_EXPLICIT=0
[[ -n "${BOSS_EMAIL_DEV_INBOX:-}" ]] && MAILPIT_EXPLICIT=1
NONINTERACTIVE=0
SKIP_MODEL_KEY=0
OPENAI_KEY_PRESET="${OPENAI_API_KEY:-}"
ANTHROPIC_KEY_PRESET="${ANTHROPIC_API_KEY:-}"
GOOGLE_KEY_PRESET="${GOOGLE_API_KEY:-}"
XAI_KEY_PRESET="${XAI_API_KEY:-}"
OPENROUTER_KEY_PRESET="${OPENROUTER_API_KEY:-}"
GITHUB_TOKEN_PRESET="${BOSS_GITHUB_TOKEN:-}"
API_PORT="${BOSS_API_PORT:-8000}"
API_PORT_EXPLICIT=0
[[ -n "${BOSS_API_PORT:-}" ]] && API_PORT_EXPLICIT=1
# THE ADDRESS THE BROWSER WILL USE — not the one the server calls itself.
#
# NEXT_PUBLIC_BOSS_API_URL is compiled INTO the web bundle at image build time. Defaulting it
# to 127.0.0.1 is right on a laptop and wrong on every server: the browser then tries to reach
# the API on the machine it is running on, which is the operator's, and every preview link
# points at nothing while the previews themselves are fine. Empty means "this is a laptop".
PUBLIC_URL="${BOSS_PUBLIC_URL:-}"
# Set when this run was told an address. Unset means "keep the URL a previous .env already
# has" — writing 127.0.0.1 over it rebuilds the console against the operator's laptop.
PUBLIC_URL_EXPLICIT=0
if [ -n "${BOSS_PUBLIC_URL:-}" ]; then
  PUBLIC_URL_EXPLICIT=1
fi
# Hostname the browser will use for Mission Control. Empty means loopback only.
# The web listener stays on 127.0.0.1 either way. A previous .env keeps its origin
# unless this run passed --console-origin or BOSS_CONSOLE_PUBLIC_ORIGIN.
CONSOLE_ORIGIN="${BOSS_CONSOLE_PUBLIC_ORIGIN:-}"
CONSOLE_ORIGIN_EXPLICIT=0
CONSOLE_ORIGIN_FROM_FLAG=0
if [ -n "${BOSS_CONSOLE_PUBLIC_ORIGIN:-}" ]; then
  CONSOLE_ORIGIN_EXPLICIT=1
fi
# Host address published for the API. Web, Postgres, and Infisical stay on loopback.
# Unset means 127.0.0.1, and a rerun keeps a previous bind unless this run set one.
API_BIND="127.0.0.1"
API_BIND_EXPLICIT=0
API_BIND_FROM_FLAG=0
if [ "${BOSS_API_BIND+x}" = x ]; then
  API_BIND="${BOSS_API_BIND}"
  API_BIND_EXPLICIT=1
fi
# BUILT-IN TLS (THREAT_MODEL R9; docs/community/tls.md). Off by default: HTTP on loopback is
# right for a localhost install. --tls serves the console (and the API on BOSS_TLS_API_PORT)
# over HTTPS through a bundled Caddy with its own local certificate authority; --tls-cert and
# --tls-key serve your certificate instead. A rerun keeps the previous TLS settings unless this
# run passed a TLS flag or exported BOSS_TLS.
TLS_MODE=""
TLS_CERT=""
TLS_KEY=""
TLS_BIND=""
TLS_API_PORT=""
TLS_EXPLICIT=0
if [ -n "${BOSS_TLS+x}" ]; then
  TLS_MODE="${BOSS_TLS}"; TLS_EXPLICIT=1
  TLS_CERT="${BOSS_TLS_CERT_FILE:-}"; TLS_KEY="${BOSS_TLS_KEY_FILE:-}"
fi
# The bind and the API port are kept from the previous .env unless this run set them.
TLS_BIND="${BOSS_TLS_BIND:-}"
TLS_API_PORT="${BOSS_TLS_API_PORT:-}"
# DEV AUTONOMY (BOSSAPP-1441): dev | prod. In development BOSS answers its own approval cards and
# logs them; in production it asks a person before it deploys or merges. Unset here, a laptop
# (macOS, Colima) is dev and everything else is prod (default_install_tier). A rerun keeps the
# previous tier unless this run passed --install-tier or BOSS_INSTALL_TIER.
# THE DEFAULT TIER, never blank (#307 review): a public console origin is prod; on macOS (a laptop,
# Colima, Docker Desktop) a loopback or empty origin is dev; any other host is prod — a Linux
# server reached through an SSH tunnel has a localhost origin too, so loopback proves nothing
# there. A Linux laptop passes --install-tier dev. Usage: default_install_tier ORIGIN UNAME
default_install_tier() {
  case "$1" in
    "" | http://localhost | http://localhost:* | http://localhost/* \
      | https://localhost | https://localhost:* | https://localhost/* \
      | http://127.0.0.1 | http://127.0.0.1:* | http://127.0.0.1/* \
      | http://\[::1\] | http://\[::1\]:* | http://\[::1\]/*)
      # Windows is a desktop running Docker Desktop, like a Mac.
      case "$2" in Darwin|Windows) echo dev ;; *) echo prod ;; esac ;;
    *) echo prod ;;
  esac
}
INSTALL_TIER="${BOSS_INSTALL_TIER:-}"
INSTALL_TIER_EXPLICIT=0
if [ -n "${BOSS_INSTALL_TIER:-}" ]; then
  INSTALL_TIER_EXPLICIT=1
fi
_INSTALLER_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONSOLE_ORIGIN_PY="${_INSTALLER_ROOT}/scripts/install/console_origin.py"
WEB_PORT="${BOSS_WEB_PORT:-3000}"
WEB_PORT_EXPLICIT=0
[[ -n "${BOSS_WEB_PORT:-}" ]] && WEB_PORT_EXPLICIT=1
PG_PORT="${BOSS_POSTGRES_PORT:-5432}"
PG_PORT_EXPLICIT=0
[[ -n "${BOSS_POSTGRES_PORT:-}" ]] && PG_PORT_EXPLICIT=1
BIND_ADDRESS="127.0.0.1"
COMPOSE_PROFILES=""
# WHERE THIS INSTALL KEEPS ITS SECRETS. Both options stay inside your own infrastructure; the
# difference is two containers and about 400MB, not who holds the data. See --help.
SECRET_STORE="${BOSS_SECRET_STORE:-database}"
DOCKER=(docker)
INSTALL_DEPS=1
DISCOVER_SUBSCRIPTIONS=0
CONNECT_CODEX=0
CONNECT_CLAUDE=0
CONNECT_CLAUDE_LOCAL=0
CONNECT_GROK_LOCAL=0
INSTALL_CODING_CLIS=0
ACCEPT_DATABASE_FALLBACK=0
# Look for model keys and subscriptions already on this machine after the stack is healthy.
# Finding is read only. Copying a login into BOSS needs a yes at the prompt, or --yes
# together with --connect-found.
AUTO_DISCOVER=1
CONNECT_FOUND=0
# The local model (Ollama). Offered at a terminal when no model is usable; --install-ollama
# sets it up unattended; --no-local-model never offers it.
INSTALL_OLLAMA=0
LOCAL_MODEL=""
NO_LOCAL_MODEL=0
REBIND_OLLAMA=0
INSTALL_BOSS_COMMAND=1
SECRET_STORE_EXPLICIT=0
if [ -n "${BOSS_SECRET_STORE:-}" ]; then
  SECRET_STORE_EXPLICIT=1
fi

usage() {
  cat <<EOF
BOSS Community installer

Usage:
  curl -fsSL <website>/install.sh | bash        (see docs/community/QUICKSTART.md)
  ./install.sh [options]

Every option is optional. Defaults: ~/boss, the newest release (a rerun keeps the release
it installed), the database secret store, Mission Control on, and loopback-only listeners.

After install, the \`boss\` command runs the lifecycle from any directory:
  boss status | open | password | doctor | logs | connect | upgrade | update | uninstall

Options:
  --dir PATH              Install directory (default: ~/boss)
  --yes, -y               Never ask a question. Starts without a model key if none is found
  --no-web                Skip Mission Control web console
  --web                   Enable Mission Control on an install previously made without it
  --with-mailpit          Add a local test inbox (Mailpit): mail stays on this machine. Off by
                          default; also BOSS_EMAIL_DEV_INBOX=1. --no-mailpit turns it off again
  --public-url URL        Browser-reachable API URL when using a reverse proxy
  --console-origin URL    HTTPS origin for Mission Control (DNS hostname, no path).
                          The web listener stays on 127.0.0.1. See docs/community/hostname.md
  --install-tier dev|prod Development (BOSS acts and logs) or production (BOSS asks before it
                          deploys or merges). Default: dev on macOS with no public
                          --console-origin, prod everywhere else
  --api-bind ADDRESS      Address that accepts API connections (default 127.0.0.1).
                          127.0.0.1, 0.0.0.0, or one IPv4/IPv6 address. See docs/community/hostname.md
  --api-port N            Host port for API (default 8000)
  --tls                   Serve Mission Control (and the API) over HTTPS through a bundled
                          Caddy with its own local certificate authority. Needs
                          --console-origin https://HOST (the name the certificate is for).
                          Off by default; localhost installs stay plain HTTP on 127.0.0.1.
                          See docs/community/tls.md
  --tls-cert FILE         Serve your own certificate (PEM, full chain) instead; implies --tls
  --tls-key FILE          The certificate's private key (PEM); needed with --tls-cert
  --tls-bind ADDRESS      Address the HTTPS ports are published on (default 0.0.0.0)
  --tls-api-port N        Host port for the API over HTTPS (default 8443; 0 turns it off)
  --no-tls                Turn the built-in TLS proxy off again
  --web-port N            Host port for web (default 3000)
  --postgres-port N       Host port for Postgres (default 5432)
  --ref REF               Release tag, branch, or full commit SHA to install. Default: the
                          ref this install recorded in .boss-release, else the newest
                          release tag. Recorded for reruns and \`boss upgrade\`.
                          BOSS_CHANNEL=rc in the environment follows release candidates
                          too (stable: final releases only); recorded in .boss-release
  --backup-dir PATH      Private recovery backup location for an upgrade
  --skip-model-key        Do not ask for a model key (API starts; model calls fail closed)
  --no-install-deps       Do not install missing VM packages
  --connect-found         Connect what was found on this machine without asking: a Codex,
                          Claude Code or Grok Build sign-in inside the BOSS container, and
                          Ollama. Needed for --yes to connect anything. A sign-in needs a
                          person at a terminal and is skipped without one
  --install-ollama        Set up a free local model without asking: install Ollama if
                          missing, start it, make it reachable from the BOSS containers,
                          pull the model, connect it. When no hosted model is connected it
                          becomes every role's model. At a terminal BOSS offers this when
                          no model is usable; --yes alone never installs it
  --local-model NAME      The Ollama model to pull (default qwen2.5-coder:7b)
  --no-local-model        Never offer the local model
  --rebind-ollama         Allow --install-ollama to move an Ollama you already had from
                          127.0.0.1 to the Docker bridge address (Linux). Without it an
                          unattended run leaves an existing Ollama alone and says how
  --no-discover           Do not look for model keys and subscriptions on this machine
  --use-shell-proxy       Save this shell's HTTPS_PROXY / NO_PROXY as BOSS's outbound proxy
                          (BOSS_UPSTREAM_PROXY). Without it, the shell's proxy is never used
  --no-boss-command       Do not install the \`boss\` command on PATH
  --discover-subscriptions  Check Claude, Codex and Grok CLIs on this VM (no credential transfer)
  --install-coding-clis  Install missing official Claude, Codex and Grok coding CLIs on this VM
  --connect-codex        Sign Codex in inside BOSS through its own login (you open the link
                          it prints and enter the code), then prove it. Needs a terminal;
                          without one the installer says to run: boss connect codex
  --connect-claude       The same for Claude Code (you paste back the code its page shows)
  --connect-claude-local Record the CLI-owned Claude login made inside the API container
  --connect-grok-local   Record the CLI-owned Grok login made inside the API container
  --secret-store WHICH    database (default) or infisical. Both stay on your own machine:
                            database   4 containers. Credentials are held by BOSS's own
                                       Postgres. Lean.
                            infisical  6 containers, ~400MB more. Bundled Infisical secret
                                       store, bootstrapped and wired up for you. Credentials
                                       are referenced rather than held, and rotate cleanly.
  -h, --help              Show this help

Web, Postgres, and the optional secret store bind to 127.0.0.1.
The API binds to 127.0.0.1 unless you pass --api-bind. Authentication stays required.
Console hostname and API bind are documented in docs/community/hostname.md.
--bind-address is not a way to publish ports.

Environment overrides:
  BOSS_INSTALL_DIR, OPENAI_API_KEY, ANTHROPIC_API_KEY, GOOGLE_API_KEY, XAI_API_KEY,
  OPENROUTER_API_KEY, BOSS_GITHUB_TOKEN, BOSS_REPO_URL, BOSS_REPO_REF, BOSS_API_PORT,
  BOSS_WEB_PORT, BOSS_POSTGRES_PORT, BOSS_PUBLIC_URL, BOSS_CONSOLE_PUBLIC_ORIGIN,
  BOSS_API_BIND, BOSS_SECRET_STORE, BOSS_BIN_DIR (where \`boss\` goes)

  Do not pass API keys or tokens as arguments. The shell saves them in history
  and process listings. Export them, or paste the OpenAI key at the hidden prompt.
  An exported provider key is saved to the private .env (never printed).

Examples:
  ./install.sh --dir "\$PWD" --ref v1.5.5        (BOSS Community 1.5.5, the latest release)
  ./install.sh --dir "\$PWD" --yes --skip-model-key
  ./install.sh --dir "\$PWD" --ref REVIEWED_COMMIT --backup-dir "\$HOME/boss-backups"
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --yes|-y) NONINTERACTIVE=1; shift ;;
    --no-install-deps) INSTALL_DEPS=0; shift ;;
    --discover-subscriptions) DISCOVER_SUBSCRIPTIONS=1; shift ;;
    --install-coding-clis) INSTALL_CODING_CLIS=1; DISCOVER_SUBSCRIPTIONS=1; shift ;;
    --connect-codex) CONNECT_CODEX=1; DISCOVER_SUBSCRIPTIONS=1; shift ;;
    --connect-claude) CONNECT_CLAUDE=1; DISCOVER_SUBSCRIPTIONS=1; shift ;;
    --connect-claude-local) CONNECT_CLAUDE_LOCAL=1; DISCOVER_SUBSCRIPTIONS=1; shift ;;
    --connect-grok-local) CONNECT_GROK_LOCAL=1; DISCOVER_SUBSCRIPTIONS=1; shift ;;
    # Retired: a subscription signs in inside BOSS, so there is no credential to store.
    --accept-database-fallback) ACCEPT_DATABASE_FALLBACK=1; shift ;;
    --connect-found) CONNECT_FOUND=1; shift ;;
    --install-ollama) INSTALL_OLLAMA=1; shift ;;
    --local-model)
      LOCAL_MODEL="${2:-}"
      [[ "$LOCAL_MODEL" =~ ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$ ]] ||
        die "--local-model takes an Ollama model name, for example qwen2.5-coder:7b"
      shift 2 ;;
    --no-local-model) NO_LOCAL_MODEL=1; shift ;;
    --rebind-ollama) REBIND_OLLAMA=1; shift ;;
    --no-discover) AUTO_DISCOVER=0; shift ;;
    --use-shell-proxy) BOSS_USE_SHELL_PROXY=1; shift ;;
    --no-boss-command) INSTALL_BOSS_COMMAND=0; shift ;;
    --openai-key|--anthropic-key|--github-token|--openai-key=*|--anthropic-key=*|--github-token=*)
      die "Refusing a secret on the command line. It would be saved in shell history and process listings. Export OPENAI_API_KEY, ANTHROPIC_API_KEY, or BOSS_GITHUB_TOKEN, or paste the OpenAI key at the hidden prompt." ;;
    --no-web) WITH_WEB=0; WEB_EXPLICIT=1; shift ;;
    --web) WITH_WEB=1; WEB_EXPLICIT=1; shift ;;
    --with-mailpit) WITH_MAILPIT=1; MAILPIT_EXPLICIT=1; shift ;;
    --no-mailpit) WITH_MAILPIT=0; MAILPIT_EXPLICIT=1; shift ;;
    --public-url) PUBLIC_URL="$2"; PUBLIC_URL_EXPLICIT=1; shift 2 ;;
    --console-origin)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "pass one https origin" >&2
        exit 2
      fi
      CONSOLE_ORIGIN="$(normalize_console_origin "$2")" || exit $?
      CONSOLE_ORIGIN_EXPLICIT=1
      CONSOLE_ORIGIN_FROM_FLAG=1
      shift 2 ;;
    --install-tier)
      case "${2:-}" in
        dev|prod) INSTALL_TIER="$2"; INSTALL_TIER_EXPLICIT=1; shift 2 ;;
        *) echo "--install-tier takes dev or prod" >&2; exit 2 ;;
      esac ;;
    --api-bind)
      if [[ $# -lt 2 ]]; then
        echo "API bind must be 127.0.0.1, 0.0.0.0, or a single IPv4 or IPv6 address" >&2
        exit 2
      fi
      API_BIND="$(normalize_api_bind "$2")" || exit $?
      API_BIND_EXPLICIT=1
      API_BIND_FROM_FLAG=1
      shift 2 ;;
    --tls) TLS_MODE="${TLS_CERT:+files}"; TLS_MODE="${TLS_MODE:-internal}"; TLS_EXPLICIT=1; shift ;;
    --tls-cert)
      [[ $# -ge 2 && -n "${2:-}" ]] || die "--tls-cert takes a certificate file"
      TLS_CERT="$2"; TLS_MODE=files; TLS_EXPLICIT=1; shift 2 ;;
    --tls-key)
      [[ $# -ge 2 && -n "${2:-}" ]] || die "--tls-key takes a private key file"
      TLS_KEY="$2"; TLS_MODE=files; TLS_EXPLICIT=1; shift 2 ;;
    --tls-bind)
      [[ $# -ge 2 && -n "${2:-}" ]] || die "--tls-bind takes an IP address such as 0.0.0.0"
      TLS_BIND="$2"; shift 2 ;;
    --tls-api-port)
      [[ "${2:-}" =~ ^[0-9]+$ ]] || die "--tls-api-port takes a port number (0 turns it off)"
      TLS_API_PORT="$2"; shift 2 ;;
    --no-tls) TLS_MODE=off; TLS_CERT=""; TLS_KEY=""; TLS_EXPLICIT=1; shift ;;
    --bind-address) die "--bind-address is no longer supported; Community binds API/web to loopback. Use an SSH tunnel or HTTPS reverse proxy." ;;
    --api-port) API_PORT="$2"; API_PORT_EXPLICIT=1; shift 2 ;;
    --web-port) WEB_PORT="$2"; WEB_PORT_EXPLICIT=1; shift 2 ;;
    --postgres-port) PG_PORT="$2"; PG_PORT_EXPLICIT=1; shift 2 ;;
    --ref) BOSS_REPO_REF="$2"; REF_EXPLICIT=1; REF_SOURCE="explicit"; shift 2 ;;
    --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
    --skip-model-key) SKIP_MODEL_KEY=1; shift ;;
    --secret-store)
      SECRET_STORE="$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')"; shift 2
      SECRET_STORE_EXPLICIT=1
      case "$SECRET_STORE" in database|infisical) ;; *) die "--secret-store must be database or infisical" ;; esac ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown option: $1 (try --help)" ;;
  esac
done
if [[ "$CONNECT_CLAUDE" -eq 1 && "$CONNECT_CLAUDE_LOCAL" -eq 1 ]]; then
  die "Choose --connect-claude or --connect-claude-local, not both."
fi

if [[ "$ACCEPT_DATABASE_FALLBACK" -eq 1 ]]; then
  ui_warn 'Ignoring --accept-database-fallback: a subscription signs in inside BOSS through its own login, so nothing is stored from this machine.'
fi

if [[ -n "${BOSS_PREUPGRADE_BACKUP_DIR:-}" ]]; then
  ui_warn 'Ignoring a legacy pre-upgrade backup path; this installer will make its own fresh snapshot before updating source.'
fi

# A value inherited from the environment is explicit, same as the flag.
# Checked before the banner so a bad origin or bind never starts an install.
# A flag already normalized above wins over the environment.
if [[ "$CONSOLE_ORIGIN_FROM_FLAG" -eq 0 && -n "$CONSOLE_ORIGIN" ]]; then
  CONSOLE_ORIGIN="$(normalize_console_origin "$CONSOLE_ORIGIN")" || exit $?
fi
if [[ "$API_BIND_FROM_FLAG" -eq 0 && "$API_BIND_EXPLICIT" -eq 1 ]]; then
  API_BIND="$(normalize_api_bind "$API_BIND")" || exit $?
fi
# TLS flags, checked before anything is installed. The certificate files are referenced, not
# copied (a renewal replaces them in place), so they must be absolute paths that exist here.
if [[ "$TLS_MODE" == files ]]; then
  [[ -n "$TLS_CERT" && -n "$TLS_KEY" ]] || die "--tls-cert and --tls-key go together (docs/community/tls.md)"
  for _tls_f in "$TLS_CERT" "$TLS_KEY"; do
    [[ -f "$_tls_f" && -r "$_tls_f" ]] || die "TLS file not found or not readable: $_tls_f"
  done
  TLS_CERT="$(cd "$(dirname "$TLS_CERT")" && pwd -P)/$(basename "$TLS_CERT")"
  TLS_KEY="$(cd "$(dirname "$TLS_KEY")" && pwd -P)/$(basename "$TLS_KEY")"
  unset _tls_f
fi
[[ "$TLS_MODE" != off ]] || TLS_MODE=""

# A ref reaches git as an argument. Refuse option-looking or odd names before any action.
ref_is_valid() {
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ && "$1" != *..* && "$1" != *.lock ]]
}
if [[ "$REF_EXPLICIT" -eq 1 ]] && ! ref_is_valid "$BOSS_REPO_REF"; then
  die "--ref must be a release tag, branch name, or full commit SHA."
fi

# Expand ~
INSTALL_DIR="${INSTALL_DIR/#\~/$HOME}"
if [[ -n "${BOSS_BIND_ADDRESS:-}" && "$BOSS_BIND_ADDRESS" != 127.0.0.1 ]]; then
  die "BOSS_BIND_ADDRESS is no longer supported; Community binds API/web to loopback. Use an SSH tunnel or HTTPS reverse proxy."
fi

# A pipe occupies stdin. Read questions from the terminal so the one-liner is interactive.
# In unattended shells, choose safe defaults rather than reading the rest of install.sh.
if [[ "$NONINTERACTIVE" -eq 0 ]] && ! (: </dev/tty) 2>/dev/null; then
  NONINTERACTIVE=1
fi

# ask_yes "Question" -> status 0 only for an explicit yes typed at the terminal.
# Non-interactive runs answer no; --connect-found is the only unattended yes.
ask_yes() {
  local reply=""
  [[ "$NONINTERACTIVE" -eq 0 ]] || return 1
  read -r -p "$(echo -e "  ${BOLD}$1${NC} ${MUTED}[y/N]${NC} ")" reply </dev/tty || return 1
  case "$(printf '%s' "$reply" | tr '[:upper:]' '[:lower:]')" in
    y|yes) return 0 ;;
  esac
  return 1
}

prompt_secret() {
  local q="$1"
  if [[ "$NONINTERACTIVE" -eq 1 ]]; then
    REPLY=""
    return
  fi
  read -r -s -p "$(echo -e "${BOLD}$q${NC}: ")" REPLY </dev/tty || true
  echo ""
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1
}

install_coding_clis() {
  [[ "$INSTALL_CODING_CLIS" -eq 1 ]] || return 0
  # The official native installers install per user, so never run them through sudo.
  # Download first: a failed HTTP fetch must never execute a partial shell script.
  export PATH="$HOME/.local/bin:$HOME/.grok/bin:$HOME/.codex/bin:$PATH"
  local spec name binary url shell script
  for spec in \
      'Claude|claude|https://claude.ai/install.sh|bash' \
      'Codex|codex|https://chatgpt.com/codex/install.sh|sh' \
      'Grok|grok|https://x.ai/cli/install.sh|bash'; do
    IFS='|' read -r name binary url shell <<< "$spec"
    if need_cmd "$binary" && "$binary" --version >/dev/null 2>&1; then
      ui_ok "$name CLI already installed"
      continue
    fi
    ui_step "Installing $name CLI from its official installer"
    script="$(mktemp)"
    if ! curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 "$url" -o "$script"; then
      rm -f "$script"
      die "$name installer could not be downloaded from $url"
    fi
    if ! "$shell" "$script" </dev/null; then
      rm -f "$script"
      die "$name installer failed. BOSS core install has not started."
    fi
    rm -f "$script"
    hash -r
    need_cmd "$binary" && "$binary" --version >/dev/null 2>&1 ||
      die "$name installer completed but $binary --version failed; check the installer's PATH instructions."
    ui_ok "$name CLI ready"
  done
}

# ---- preflight -------------------------------------------------------------
ui_banner

# Every failure after this point names the step it stopped in. The status is unchanged.
on_exit() {
  local rc=$?
  if [[ "$rc" -ne 0 && -n "$CURRENT_STEP" ]]; then
    echo -e "  ${RED}✗${NC} Stopped during: ${CURRENT_STEP}" >&2
    echo -e "    Nothing was deleted. Fix the cause above, then run the same command again." >&2
  fi
}
trap on_exit EXIT

ui_step "Checking your machine"

OS="$(uname -s 2>/dev/null || echo unknown)"
ARCH="$(uname -m 2>/dev/null || echo unknown)"
ui_info "OS: $OS  arch: $ARCH"

install_vm_deps() {
  if [[ "$OS" == Darwin ]]; then
    need_cmd git || ui_err "git is missing. Install Apple's command line tools: xcode-select --install"
    need_cmd docker || ui_err "Docker CLI is missing. For Colima: brew install colima docker docker-compose docker-buildx"
    if need_cmd docker && ! docker compose version >/dev/null 2>&1; then
      ui_err "Docker Compose plugin is missing. Install docker-compose and follow Homebrew's CLI plugin instructions."
    fi
    need_cmd python3 || ui_err "Python 3 is missing. xcode-select --install provides it."
    need_cmd curl || ui_err "curl is missing. Install curl before continuing."
    need_cmd openssl || ui_err "OpenSSL is missing. Install openssl before continuing."
    die "Install the missing tools and start your Docker runtime (Colima or Docker Desktop), then rerun. See docs/community/COLIMA.md."
  fi
  if [[ "$OS" == Windows ]]; then
    # Git Bash runs this script, so git, curl and OpenSSL come with Git for Windows.
    need_cmd git || ui_err "git is missing. Install Git for Windows: winget install Git.Git"
    need_cmd docker || ui_err "Docker CLI is missing. Install Docker Desktop: winget install Docker.DockerDesktop"
    if need_cmd docker && ! docker compose version >/dev/null 2>&1; then
      ui_err "Docker Compose v2 is missing. It ships with Docker Desktop; update Docker Desktop."
    fi
    need_cmd python3 || ui_err "Python 3 is missing. Install it from python.org or: winget install Python.Python.3.12 (the Microsoft Store alias does not count)."
    need_cmd curl || ui_err "curl is missing. It ships with Git for Windows; reinstall Git for Windows."
    need_cmd openssl || ui_err "OpenSSL is missing. It ships with Git for Windows; reinstall Git for Windows."
    die "Install the missing tools and start Docker Desktop, then rerun. See docs/community/WINDOWS.md."
  fi
  [[ "$INSTALL_DEPS" -eq 1 ]] || die "Missing dependencies. Remove --no-install-deps to install them."
  [[ "$OS" == Linux && -f /etc/os-release ]] || die "Automatic dependencies require Ubuntu or Debian Linux. Install git, curl, Docker Engine and Compose manually."
  # shellcheck disable=SC1091
  . /etc/os-release
  case "$ID:$VERSION_ID" in
    ubuntu:22.04|ubuntu:24.04|debian:12|debian:13) ;;
    *) die "Automatic dependencies support Ubuntu 22.04/24.04 and Debian 12/13; found ${PRETTY_NAME:-$ID}." ;;
  esac
  need_cmd apt-get && need_cmd dpkg || die "apt-get and dpkg are required for VM bootstrap."
  local admin=()
  if [[ "$(id -u)" -ne 0 ]]; then
    need_cmd sudo || die "Install sudo or run as root to install missing VM packages."
    # Some cloud images allow passwordless package commands but reject sudo -v.
    # Test access through the real operation, without prompting in a piped install.
    admin=(sudo -n)
    # A person at a terminal can type the sudo password once; --yes never prompts.
    if [[ "$NONINTERACTIVE" -eq 0 ]] && ! sudo -n true 2>/dev/null; then
      ui_info "Installing git, Python 3 and Docker needs administrator access. sudo asks for your password once."
      sudo -v </dev/tty || die "Administrator access is needed to install missing packages. Nothing was changed."
    fi
  fi
  ui_step "Installing missing VM dependencies"
  "${admin[@]}" env DEBIAN_FRONTEND=noninteractive apt-get update -qq ||
    die "Could not update VM packages. Check package sources, network, and noninteractive administrator access."
  "${admin[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y ca-certificates curl git make openssl python3
  if ! need_cmd docker || ! docker compose version >/dev/null 2>&1; then
    # Replacing an existing container runtime can interrupt unrelated workloads.
    for pkg in docker.io docker-compose docker-compose-v2 podman-docker containerd runc; do
      if dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q 'install ok installed'; then
        die "Existing $pkg needs a manual Docker/Compose upgrade; leaving it untouched."
      fi
    done
    "${admin[@]}" install -m 0755 -d /etc/apt/keyrings
    local docker_key
    docker_key="$(mktemp)"
    if ! curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o "$docker_key"; then
      rm -f "$docker_key"
      die "Could not fetch Docker's package signing key."
    fi
    "${admin[@]}" install -m 0644 "$docker_key" /etc/apt/keyrings/docker.asc
    rm -f "$docker_key"
    local codename="${VERSION_CODENAME}"
    if [[ "$ID" == ubuntu ]]; then codename="${UBUNTU_CODENAME:-$VERSION_CODENAME}"; fi
    printf 'Types: deb\nURIs: https://download.docker.com/linux/%s\nSuites: %s\nComponents: stable\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/docker.asc\n' "$ID" "$codename" "$(dpkg --print-architecture)" |
      "${admin[@]}" tee /etc/apt/sources.list.d/docker.sources >/dev/null
    "${admin[@]}" env DEBIAN_FRONTEND=noninteractive apt-get update -qq
    "${admin[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  fi
  if need_cmd systemctl; then
    "${admin[@]}" systemctl enable --now docker || die "Docker installed, but its service did not start."
  fi
}

if ! need_cmd git || ! need_cmd curl || ! need_cmd openssl || ! need_cmd python3 || ! need_cmd docker || ! docker compose version >/dev/null 2>&1 || { [[ "$OS" == Linux ]] && ! need_cmd make; }; then
  install_vm_deps
fi
need_cmd git && need_cmd curl && need_cmd openssl && need_cmd python3 && need_cmd docker ||
  die "git, curl, OpenSSL, Python 3 and Docker are required."
if [[ "$OS" == Linux ]]; then
  need_cmd make || die "make is required for the Community command targets. Remove --no-install-deps to install it on supported VMs."
fi

# Adding the current user to the docker group would grant root-equivalent access and does
# not take effect in this shell. Use sudo for this install when the socket requires it.
# The Docker context this install was made with (BOSS_DOCKER_CONTEXT in .env), when this shell
# names none: a rerun or upgrade reaches the same daemon (Colima beside Docker Desktop).
if [ -z "${DOCKER_CONTEXT:-}${DOCKER_HOST:-}" ] && [ -f "$INSTALL_DIR/.env" ]; then
  _saved_context="$(grep -E '^BOSS_DOCKER_CONTEXT=' "$INSTALL_DIR/.env" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  if [ -n "$_saved_context" ]; then
    export DOCKER_CONTEXT="$_saved_context"
    ui_info "Docker context: $_saved_context (saved in .env as BOSS_DOCKER_CONTEXT)"
  fi
fi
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

if ! docker info >/dev/null 2>&1; then
  if boss_docker_unavailable_hint; then exit 1; fi
  boss_sudo_scope_safe "$INSTALL_DIR/.env" || { echo "Cannot safely use sudo for this Docker selection. Use direct Docker access for custom projects, contexts or connection settings." >&2; exit 1; }
  if [[ "$OS" == Linux && "$(id -u)" -ne 0 ]] && need_cmd sudo && sudo -n docker --host unix:///var/run/docker.sock info >/dev/null 2>&1; then
    DOCKER=(sudo -n docker --host unix:///var/run/docker.sock)
  elif [[ "$OS" == Linux && "$(id -u)" -ne 0 && "$NONINTERACTIVE" -eq 0 ]] && need_cmd sudo &&
       ui_info "Docker needs administrator access for this user. sudo may ask for your password." &&
       sudo -v </dev/tty && sudo -n docker --host unix:///var/run/docker.sock info >/dev/null 2>&1; then
    DOCKER=(sudo -n docker --host unix:///var/run/docker.sock)
  else
    die "Docker daemon is unavailable. Start Docker and rerun; on Linux ensure noninteractive sudo access to Docker."
  fi
fi
ui_ok "Docker daemon is running"
if "${DOCKER[@]}" compose version >/dev/null 2>&1; then
  COMPOSE=("${DOCKER[@]}" compose)
elif [[ "${DOCKER[0]}" != sudo ]] && need_cmd docker-compose; then
  COMPOSE=(docker-compose)
else
  die "Docker Compose v2 is required."
fi
ui_ok "Docker Compose: $("${COMPOSE[@]}" version 2>/dev/null | head -1)"
install_coding_clis

# Port checks (best-effort)
port_in_use() {
  local p="$1"
  if need_cmd lsof; then
    lsof -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1
  elif need_cmd ss; then
    ss -lnt 2>/dev/null | grep -q ":$p "
  elif [[ "$OS" == Windows ]] && need_cmd netstat; then
    netstat -an -p TCP 2>/dev/null | tr -d '\r' | grep -E "LISTENING" | grep -q -E "[:.]$p[[:space:]]"
  else
    return 1
  fi
}
for p in "$API_PORT" "$WEB_PORT" "$PG_PORT"; do
  if port_in_use "$p"; then
    ui_warn "Port $p is already in use — installer will still try; override with --api-port / --web-port / --postgres-port if needed."
  fi
done

# ---- prompts ---------------------------------------------------------------
ui_step "Choosing settings"

# No questions for what has a safe default. --dir, --no-web and --secret-store change them.
ui_ok "Install dir: $INSTALL_DIR"

# ---- storage advice -------------------------------------------------------
# The checkout filesystem and the daemon's image store may be different disks.
# These are planning measurements, not an installation admission threshold.
report_disk_space() {
  local label="$1" path="$2" free_kb
  _last_free_kb=""
  if ! need_cmd df || ! free_kb="$(df -Pk "$path" 2>/dev/null | awk 'NR==2{print $4}')" ||
     [[ ! "$free_kb" =~ ^[0-9]+$ ]]; then
    ui_warn "$label: free space could not be measured."
    return
  fi
  _last_free_kb="$free_kb"
  ui_info "$label ($path): $(awk -v kb="$free_kb" 'BEGIN {printf "%.1f", kb/1048576}') GiB free."
  if [[ "$free_kb" -lt 80000000 ]]; then
    ui_warn "$label has less than about 80 GB free; builds and agent work may need more space. This is advisory."
  fi
}
_disk_path="$INSTALL_DIR"
while [[ ! -e "$_disk_path" && "$_disk_path" != / && "$_disk_path" != . ]]; do
  _disk_path="$(dirname "$_disk_path")"
done
report_disk_space "Install filesystem" "$_disk_path"

# Never df a remote daemon's path on this host, or treat Desktop's host free
# space as free space inside its VM. An inaccessible local path is unknown too.
_docker_endpoint=""
if [[ -n "${DOCKER_HOST:-}" && -z "${DOCKER_CONTEXT:-}" ]]; then
  _docker_endpoint="$DOCKER_HOST"
else
  _docker_endpoint="$("${DOCKER[@]}" context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)"
fi
_docker_root=""; _docker_os=""
if [[ "$OS" == Linux && "$_docker_endpoint" == unix://* ]]; then
  IFS='|' read -r _docker_root _docker_os <<< "$("${DOCKER[@]}" info --format '{{.DockerRootDir}}|{{.OperatingSystem}}' 2>/dev/null || true)"
fi
if [[ "$_docker_root" == /* && -d "$_docker_root" && -n "$_docker_os" && "$_docker_os" != *"Docker Desktop"* ]]; then
  report_disk_space "Docker image-store filesystem" "$_docker_root"
else
  ui_warn "Docker image-store free space is unknown here. Check the selected Docker host or Docker Desktop disk settings; install filesystem space is not Docker-store headroom."
fi
ui_info "About 100 GB of working capacity is recommended for images, cache and agent work (the images include Java and Go by default); actual needs vary."
# WHAT THE FIRST BUILD NEEDS (BOSSAPP-1447): the images and the build cache while building, then
# room to work. Said as a number before the build, not found out as "no space left" during it.
BOSS_INSTALL_NEEDS_GB="${BOSS_INSTALL_NEEDS_GB:-21}"
if [[ "$_docker_root" == /* && -d "$_docker_root" && -n "$_docker_os" && "$_docker_os" != *"Docker Desktop"* ]]; then
  _docker_free_gb=""
  [[ ! "${_last_free_kb:-}" =~ ^[0-9]+$ ]] || _docker_free_gb=$(( _last_free_kb / 1048576 ))
  if [[ "$_docker_free_gb" =~ ^[0-9]+$ && "$_docker_free_gb" -lt "$BOSS_INSTALL_NEEDS_GB" ]]; then
    ui_warn "Docker's disk has ${_docker_free_gb} GB free; a first install needs about ${BOSS_INSTALL_NEEDS_GB} GB (the images, plus the build cache while building; it is trimmed afterwards). Free space or grow the disk first, or the build may stop with \"no space left on device\"."
  fi
  unset _docker_free_gb
else
  ui_info "A first install needs about ${BOSS_INSTALL_NEEDS_GB} GB free on Docker's disk (the images, plus the build cache while building; it is trimmed afterwards)."
fi
# ---- end storage advice ---------------------------------------------------

# A noninteractive reinstall or upgrade must retain the service profile chosen on the
# first run. Without this marker, `upgrade.sh --yes` silently added the web build to a
# headless install; on a small VM that can exhaust memory before the API is refreshed.
# Existing installs made before this marker can still use --no-web once to record it.
if [[ "$WEB_EXPLICIT" -eq 0 && -f "$INSTALL_DIR/.env" ]]; then
  case "$(grep -m 1 '^BOSS_COMMUNITY_WEB_ENABLED=' "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)" in
    0) WITH_WEB=0 ;;
    1) WITH_WEB=1 ;;
  esac
fi
# A rerun keeps the test inbox only when the operator opted in before (the marker is written
# by the opt-in alone; an install that never asked keeps it off).
if [[ "$MAILPIT_EXPLICIT" -eq 0 && -f "$INSTALL_DIR/.env" ]] &&
   grep -q '^BOSS_EMAIL_DEV_INBOX_OPTED_IN=1$' "$INSTALL_DIR/.env" 2>/dev/null; then
  WITH_MAILPIT=1
fi

OPENAI_KEY="$OPENAI_KEY_PRESET"
ANTHROPIC_KEY="$ANTHROPIC_KEY_PRESET"
GOOGLE_KEY="$GOOGLE_KEY_PRESET"
XAI_KEY="$XAI_KEY_PRESET"
OPENROUTER_KEY="$OPENROUTER_KEY_PRESET"
# A key in the environment is used without asking: exporting it for this installer is the
# consent. Names only are printed; values go to the private .env.
_exported_keys=""
[[ -z "$OPENAI_KEY" ]] || _exported_keys="$_exported_keys OPENAI_API_KEY"
[[ -z "$ANTHROPIC_KEY" ]] || _exported_keys="$_exported_keys ANTHROPIC_API_KEY"
[[ -z "$GOOGLE_KEY" ]] || _exported_keys="$_exported_keys GOOGLE_API_KEY"
[[ -z "$XAI_KEY" ]] || _exported_keys="$_exported_keys XAI_API_KEY"
[[ -z "$OPENROUTER_KEY" ]] || _exported_keys="$_exported_keys OPENROUTER_API_KEY"
# The only question: a model key, and only when nothing was exported and a person is here.
# An existing install keeps its key (restore_preserved_env.sh), so a rerun does not ask.
if [[ -z "$_exported_keys" && "$SKIP_MODEL_KEY" -eq 0 && "$NONINTERACTIVE" -eq 0 ]] &&
   ! grep -qs '^OPENAI_API_KEY=.' "$INSTALL_DIR/.env"; then
  echo ""
  ui_info "BOSS uses your own model keys and subscriptions. It also looks for existing logins after setup."
  prompt_secret "OpenAI API key (optional, press Enter to skip)"
  OPENAI_KEY="${REPLY:-}"
  [[ -z "$OPENAI_KEY" ]] || _exported_keys=" OPENAI_API_KEY"
fi
if [[ -n "$_exported_keys" ]]; then
  ui_ok "Model keys received (values not printed):${_exported_keys}"
else
  ui_info "No model key yet. BOSS starts anyway; model calls fail closed until one is connected."
fi
GITHUB_TOKEN="$GITHUB_TOKEN_PRESET"

# THE CHOICE IS THE OPERATOR'S, because the right answer depends on their machine.
#
# install.sh used to generate INFISICAL_ENCRYPTION_KEY and then never start Infisical, so every
# install had those keys written and unused and no secret store at all — which only surfaced
# later, when storing a subscription token returned "no secret store". The installer no longer
# asks: the default is the database store, --secret-store infisical chooses the bundled one,
# and whichever way it goes the install matches what was chosen.
#
# A SECOND RUN MUST NOT FORGET THE ANSWER. `remote.sh install --yes` does not repeat
# --secret-store, and the interactive prompt used to default to "1" even when this run passed
# --secret-store infisical and even when .env already held a machine-identity token. Enter, or
# -y, then started the stack without the secrets profile. The token detection is outside the
# interactive block so a non-interactive update keeps the store it already provisioned. An
# explicit --secret-store still wins, including an explicit database.
if [[ "$SECRET_STORE_EXPLICIT" -eq 0 && -f "$INSTALL_DIR/.env" ]]; then
  _prior_store="$(grep -m 1 '^BOSS_COMMUNITY_SECRET_STORE=' "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)"
  case "$_prior_store" in
    database|infisical) SECRET_STORE="$_prior_store" ;;
    *)
      if grep -qs '^BOSS_INFISICAL_TOKEN=.' "$INSTALL_DIR/.env"; then
        SECRET_STORE="infisical"
      fi ;;
  esac
fi

# THE BUNDLED PROMETHEUS AND GRAFANA come up with Mission Control (compose `web` profile):
# BOSS forwards every app's scraped series to Prometheus, and the console's Grafana and
# Dashboard links open the bundled Grafana on the loopback. Headless (--no-web) they are not
# started and BOSS's Postgres floor evaluates everything, so no address is written for them.
GRAFANA_PORT="${BOSS_GRAFANA_PORT:-$(grep -m 1 '^BOSS_GRAFANA_PORT=' "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)}"
GRAFANA_PORT="${GRAFANA_PORT:-3300}"
MON_PROMETHEUS_URL=""
MON_GRAFANA_URL=""
MON_GRAFANA_PUBLIC_URL=""
# BOSS's own /metrics (AP-P4): with the bundled Prometheus, api and worker serve it on the compose
# network (never published on the host) and Prometheus scrapes it (monitoring/prometheus.yml).
# An operator's own choice in .env is kept.
MON_METRICS_PORT="${BOSS_METRICS_PORT:-$(grep -m 1 '^BOSS_METRICS_PORT=' "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)}"
MON_METRICS_HOST="${BOSS_METRICS_HOST:-$(grep -m 1 '^BOSS_METRICS_HOST=' "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)}"
# THE LOCAL TEST INBOX (Mailpit, compose `mail` profile), only with --with-mailpit: the Email
# (SMTP) connector can then choose it, and mail lands there with nothing leaving the machine.
MAILPIT_PORT="${BOSS_MAILPIT_PORT:-$(grep -m 1 '^BOSS_MAILPIT_PORT=' "$INSTALL_DIR/.env" 2>/dev/null | cut -d= -f2- || true)}"
MAILPIT_PORT="${MAILPIT_PORT:-8025}"
MAIL_DEV_INBOX=""
MAIL_DEV_INBOX_URL=""
if [[ "$WITH_WEB" -eq 1 ]]; then
  COMPOSE_PROFILES="--profile web"
  ui_ok "Mission Control: yes (port $WEB_PORT)"
  MON_PROMETHEUS_URL="http://prometheus:9090"
  MON_GRAFANA_URL="http://grafana:3000"
  MON_GRAFANA_PUBLIC_URL="http://localhost:${GRAFANA_PORT}"
  MON_METRICS_PORT="${MON_METRICS_PORT:-9464}"
  MON_METRICS_HOST="${MON_METRICS_HOST:-0.0.0.0}"
  ui_ok "Monitoring: bundled Prometheus and Grafana (Grafana on port $GRAFANA_PORT)"
else
  ui_ok "Mission Control: skipped"
fi

if [[ "$WITH_MAILPIT" -eq 1 ]]; then
  COMPOSE_PROFILES="$COMPOSE_PROFILES --profile mail"
  MAIL_DEV_INBOX="mailpit:1025"
  MAIL_DEV_INBOX_URL="http://localhost:${MAILPIT_PORT}"
  ui_ok "Email: local test inbox (Mailpit, port $MAILPIT_PORT) — local only"
else
  ui_ok "Email: connect your mail server in Skills & MCP › Email (SMTP)"
fi

if [[ "$SECRET_STORE" == "infisical" ]]; then
  COMPOSE_PROFILES="$COMPOSE_PROFILES --profile secrets"
  ui_ok "Secret store: bundled Infisical"
else
  ui_ok "Secret store: BOSS's database (no extra containers)"
fi

# Generate an initial pre-claim bootstrap API key. On a rerun the previous value wins below
# (or remains absent after claim scrubbing, BOSSAPP-1536). Workers authenticate with short-lived,
# rotating vault-backed credentials (`BOSS_WORKER_EPHEMERAL_CREDENTIALS=true`), so fresh installs
# no longer generate a static BOSS_WORKER_API_KEY or a shared BOSS_CONSOLE_PASSWORD.
if need_cmd openssl; then
  BOSS_API_KEY="$(openssl rand -hex 24)"
else
  BOSS_API_KEY="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
fi
BOSS_WORKER_API_KEY=""
BOSS_DB_PASSWORD="boss"
if need_cmd openssl; then
  BOSS_DB_PASSWORD="$(openssl rand -hex 12)"
fi
# Fresh installs use the claim / passkey / identity flow rather than a generated shared
# BOSS_CONSOLE_PASSWORD (BOSSAPP-1536). Existing installs that already have one keep it via
# restore_preserved_env.sh until retired.
BOSS_CONSOLE_SESSION_SECRET="$(openssl rand -hex 32)"
# The knowledge-graph MCP server listens on the compose network, not loopback, so it refuses to
# start without a token (boss_engine serve-mcp). Outside agents use their own scoped keys.
BOSS_KG_MCP_HTTP_TOKEN="$(openssl rand -hex 24)"
# The database secret store's master key, kept OUT of the database (BOSSAPP-897). Without it BOSS
# generates one and keeps it in Postgres, so a database backup would carry usable secrets, and
# BOSS refuses to store a Claude sign-in at all ("needs the database store's key to live outside
# the database"). 32 random bytes, urlsafe base64 (secret_backends._load_kms_master_key). A rerun
# keeps the existing key below; secrets stored under an earlier in-database key still decrypt
# (the provisioned-key fallback) and are re-encrypted under this one when next written.
BOSS_KMS_MASTER_KEY="$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n')"
# THE INSTALL'S ID (BOSSAPP-1157): the label every container, image, volume and backup BOSS makes
# carries (`boss.install_id`); the Infra Agent's host helper deletes ONLY what carries it. Random,
# stable, kept on reruns (below) and minted for older installs by reconcile_api_credentials.py.
BOSS_INSTALL_ID="inst_$(openssl rand -hex 8)"

# The directory that contains this installer, when it is already a BOSS checkout.
# A downloaded one-liner lives in a temp file and returns nothing here.
local_installer_tree() {
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -f "$script_dir/scripts/install/community-compose.yml" ]] &&
     { [[ -d "$script_dir/.git" ]] || [[ -f "$script_dir/.git" ]]; }; then
    printf '%s\n' "$script_dir"
    return 0
  fi
  return 1
}

# Copy the checkout this script lives in. --no-local avoids hardlinks, which
# fail when the empty directory is on another volume than the source tree.
copy_local_checkout() {
  local src="$1" dest="$2" head
  head="$(git -C "$src" rev-parse HEAD)"
  ui_info "Copying this checkout ($head) into $dest"
  if [[ -e "$dest" ]]; then
    [[ -d "$dest" && -z "$(ls -A "$dest")" ]] ||
      die "$dest is not empty and is not a Git checkout. Choose --dir; nothing was removed."
    rmdir "$dest" || die "Could not use empty directory $dest."
  fi
  mkdir -p "$(dirname "$dest")"
  if ! git clone --no-local --no-checkout "$src" "$dest" </dev/null; then
    die "Could not copy this checkout into $dest."
  fi
  if ! git -C "$dest" checkout --detach "$head" </dev/null; then
    die "Could not check out $head in $dest."
  fi
}

clone_remote_source() {
  local dest="$1" empty_existing="$2"
  ui_info "Cloning $BOSS_REPO_URL ($BOSS_REPO_REF) → $dest"
  if [[ "$BOSS_REPO_REF" =~ ^[0-9a-fA-F]{40}$ ]]; then
    if git clone --no-checkout "$BOSS_REPO_URL" "$dest" </dev/null &&
       git -C "$dest" checkout --detach "$BOSS_REPO_REF" </dev/null; then
      return 0
    fi
    if [[ "$empty_existing" -eq 1 ]]; then
      die "Exact-commit clone failed; existing directory was not removed."
    fi
    die "Exact-commit clone failed; check repo visibility, URL, and commit."
  fi
  if git -c advice.detachedHead=false clone --depth 1 --branch "$BOSS_REPO_REF" "$BOSS_REPO_URL" "$dest" </dev/null; then
    return 0
  fi
  if [[ "$empty_existing" -eq 1 ]]; then
    die "Clone failed; existing directory was not removed."
  fi
  die "Clone failed; check repo visibility, URL, and ref."
}

place_fresh_source() {
  local dest="$1" empty_existing="$2" src=""
  if [[ "$REPO_URL_EXPLICIT" -eq 0 ]] && src="$(local_installer_tree)"; then
    copy_local_checkout "$src" "$dest"
    return 0
  fi
  clone_remote_source "$dest" "$empty_existing"
}

# ---- which release ----------------------------------------------------------
# The same program as pick_release in scripts/install/upgrade.sh. This file runs before a
# checkout exists, so it cannot source that helper; a test keeps the copies identical.
# stdin: tag names. $1: 1 to consider prereleases. stdout: the newest tag or nothing.
pick_release() {
  # >>> boss_pick_release
  LC_ALL=C awk -v pre="${1:-0}" '
    /^v[0-9]+(\.[0-9]+)*(-[0-9A-Za-z.]+)?$/ {
      core = substr($0, 2); label = ""
      cut = index(core, "-")
      if (cut > 0) { label = substr(core, cut + 1); core = substr(core, 1, cut - 1) }
      if (label != "" && pre != 1) next
      n = split(core, part, ".")
      if (n > 3) next
      # Numbers inside the label compare as numbers (rc10.4 after rc9, rc10.10 after rc10.9).
      key = ""
      while (match(label, /[0-9]+/)) {
        key = key substr(label, 1, RSTART - 1) sprintf("%09d", substr(label, RSTART, RLENGTH))
        label = substr(label, RSTART + RLENGTH)
      }
      label = key label
      printf "%09d.%09d.%09d.%s\t%s\n", part[1], (n >= 2 ? part[2] : 0), (n >= 3 ? part[3] : 0), (label == "" ? "~" : label), $0
    }' | LC_ALL=C sort | tail -n 1 | cut -f 2
  # <<< boss_pick_release
}
# The newest stable release; the newest prerelease only when no stable release exists.
# BOSS_CHANNEL=rc (BOSSAPP-895): an early adopter's fresh install takes the newest release,
# release candidates included.
newest_release() {
  local tags stable
  tags="$(cat)"
  if [[ "${BOSS_CHANNEL:-}" == rc ]]; then
    printf '%s\n' "$tags" | pick_release 1
    return 0
  fi
  stable="$(printf '%s\n' "$tags" | pick_release 0)"
  if [[ -n "$stable" ]]; then
    printf '%s\n' "$stable"
  else
    printf '%s\n' "$tags" | pick_release 1
  fi
}
state_value() {
  grep -m 1 "^$1=" "$INSTALL_DIR/$RELEASE_STATE_NAME" 2>/dev/null | cut -d= -f2- || true
}

# A RERUN MUST NOT MOVE A RELEASE INSTALL TO MAIN. BOSS_REPO_REF used to default to main and
# nothing recorded what was installed, so pasting the install line again (or running it with a
# new flag) fast-forwarded a v1.0 install to whatever main held that day. Order of precedence:
#   1. --ref / BOSS_REPO_REF
#   2. the ref .boss-release recorded on the last run
#   3. an older install: the release tag at HEAD, else a detached commit stays put, else main
#   4. a fresh install: the newest published release tag, else main with a warning
_src_tree=""
if [[ -z "$REF_SOURCE" ]]; then
  _remembered="$(state_value BOSS_RELEASE_REF)"
  if [[ -n "$_remembered" ]] && ref_is_valid "$_remembered"; then
    BOSS_REPO_REF="$_remembered"
    REF_SOURCE="remembered"
  elif [[ -d "$INSTALL_DIR/.git" || -f "$INSTALL_DIR/.git" ]]; then
    _head_tag="$(git -C "$INSTALL_DIR" tag --points-at HEAD 2>/dev/null | pick_release 1 || true)"
    if [[ -n "$_head_tag" ]]; then
      BOSS_REPO_REF="$_head_tag"
      REF_SOURCE="remembered"
    elif ! git -C "$INSTALL_DIR" symbolic-ref -q HEAD >/dev/null 2>&1 &&
         _head="$(git -C "$INSTALL_DIR" rev-parse --verify -q HEAD 2>/dev/null)"; then
      BOSS_REPO_REF="$_head"
      REF_SOURCE="remembered"
    else
      BOSS_REPO_REF="main"
      REF_SOURCE="default"
    fi
  elif [[ -f "$INSTALL_DIR/.boss-shipped-commit" ]] ||
       { [[ -d "$INSTALL_DIR" ]] && [[ -n "$(ls -A "$INSTALL_DIR")" ]]; }; then
    # A shipped tree has its source already; any other nonempty directory is refused below.
    BOSS_REPO_REF="main"
    REF_SOURCE="default"
  elif [[ "$REPO_URL_EXPLICIT" -eq 0 ]] && _src_tree="$(local_installer_tree)"; then
    BOSS_REPO_REF="main"
    REF_SOURCE="local"
  else
    ui_info "Looking up the newest published BOSS release"
    _tags="$(git ls-remote --tags --refs "$BOSS_REPO_URL" 'v*' </dev/null 2>/dev/null | sed 's#.*refs/tags/##' || true)"
    BOSS_REPO_REF="$(printf '%s\n' "$_tags" | newest_release)"
    if [[ -n "$BOSS_REPO_REF" ]]; then
      REF_SOURCE="release"
    else
      BOSS_REPO_REF="main"
      REF_SOURCE="default"
      ui_warn "No published release tag found at $BOSS_REPO_URL; installing main."
    fi
  fi
fi
case "$REF_SOURCE" in
  explicit) ui_ok "Release: $BOSS_REPO_REF (requested)" ;;
  remembered) ui_ok "Release: $BOSS_REPO_REF (kept from the last install; pass --ref to change)" ;;
  release) ui_ok "Release: $BOSS_REPO_REF (newest published)" ;;
  local) ui_ok "Release: this checkout" ;;
esac

# ---- fetch source ----------------------------------------------------------
ui_step "Fetching BOSS Community source"

mkdir -p "$(dirname "$INSTALL_DIR")"
if [[ -e "$INSTALL_DIR" && ! -d "$INSTALL_DIR" ]]; then
  die "$INSTALL_DIR exists and is not a directory."
fi
if [[ -d "$INSTALL_DIR/.git" || -f "$INSTALL_DIR/.git" ]]; then
  [[ -f "$INSTALL_DIR/scripts/install/community-compose.yml" ]] ||
    die "$INSTALL_DIR is a Git repository but not a BOSS checkout."
  if [[ -n "$(git -C "$INSTALL_DIR" status --porcelain --untracked-files=no)" ]]; then
    die "$INSTALL_DIR has tracked local changes. Commit or move them before updating BOSS."
  fi
  ui_info "Checking checkout at $INSTALL_DIR against $BOSS_REPO_REF"
  _installed_commit="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
  _fetch_ok=0
  if git -C "$INSTALL_DIR" fetch origin "$BOSS_REPO_REF" </dev/null; then
    _fetch_ok=1
  fi
  if [[ "$_fetch_ok" -eq 1 ]]; then
    # ^{commit}: a release tag is an annotated tag object, not the commit HEAD names.
    _fetched_commit="$(git -C "$INSTALL_DIR" rev-parse 'FETCH_HEAD^{commit}')"
    if [[ "$_installed_commit" == "$_fetched_commit" ]]; then
      ui_info "Checkout already matches $BOSS_REPO_REF"
    elif git -C "$INSTALL_DIR" merge-base --is-ancestor "$_installed_commit" "$_fetched_commit"; then
      if [[ -f "$INSTALL_DIR/.env" ]]; then
        # A pasted install command is also an upgrade command for an existing checkout.
        # Snapshot the old database, artifacts and credentials before switching source:
        # the new API may migrate the database as soon as it starts. Always create
        # this run's own snapshot; a prior path could refer to stale data even if
        # its source commit happens to match.
        _backup_bundle="$(mktemp -d)"
        _backup_helper="$_backup_bundle/backup.sh"
        if ! git -C "$INSTALL_DIR" show "$_fetched_commit:scripts/install/backup.sh" > "$_backup_helper"; then
          rm -rf "$_backup_bundle"
          die "The fetched source has no backup helper; existing checkout left unchanged."
        fi
        # The fetched backup helper and archive validator are one versioned recovery boundary.
        # Older targets without the validator keep their self-contained backup helper.
        if git -C "$INSTALL_DIR" cat-file -e "$_fetched_commit:scripts/install/backup_archive.py" 2>/dev/null; then
          if ! git -C "$INSTALL_DIR" show "$_fetched_commit:scripts/install/backup_archive.py" > "$_backup_bundle/backup_archive.py"; then
            rm -rf "$_backup_bundle"
            die "Could not prepare the fetched recovery validator; existing checkout left unchanged."
          fi
        fi
        _backup_args=(--dir "$INSTALL_DIR")
        [[ -z "$BACKUP_DIR" ]] || _backup_args+=(--backup-dir "$BACKUP_DIR")
        if ! _recovery_backup="$(bash "$_backup_helper" "${_backup_args[@]}" </dev/null)"; then
          rm -rf "$_backup_bundle"
          die "Recovery backup failed; existing source, credentials and volumes were left unchanged. Check the backup error above, start the installed database if needed, then retry."
        fi
        # Accept encrypted Format 2 archives (payload.tar.enc + validated manifest) as well as
        # legacy Format 1 archives. A manifest that names a local repositories volume (BOSSAPP-915)
        # must carry repos.tar: until a local project is published, that archive is its code's only other copy.
        _backup_ok=0
        if [[ -s "$_recovery_backup/payload.tar.enc" && -s "$_recovery_backup/manifest.json" &&
              "$(cat "$_recovery_backup/source-commit" 2>/dev/null)" == "$_installed_commit" ]]; then
          if [[ -f "$_backup_bundle/backup_archive.py" ]]; then
            python3 "$_backup_bundle/backup_archive.py" validate "$_recovery_backup" >/dev/null 2>&1 && _backup_ok=1
          else
            _backup_ok=1
          fi
        elif [[ -s "$_recovery_backup/.env" && -s "$_recovery_backup/boss.dump" &&
                -s "$_recovery_backup/artifacts.tar" &&
                ( ! -f "$_recovery_backup/manifest.json" || -s "$_recovery_backup/repos.tar" ||
                  -z "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("repos_volume") or "")' "$_recovery_backup/manifest.json" 2>/dev/null)" ) &&
                "$(cat "$_recovery_backup/source-commit" 2>/dev/null)" == "$_installed_commit" ]]; then
          _backup_ok=1
        fi
        rm -rf "$_backup_bundle"
        [[ "$_backup_ok" -eq 1 ]] ||
          die "Recovery backup is incomplete or for another source commit; existing checkout left unchanged."
        ui_ok "Private recovery backup: $_recovery_backup"
      fi
      git -C "$INSTALL_DIR" merge --ff-only FETCH_HEAD </dev/null ||
        die "Could not fast-forward; recovery backup: ${_recovery_backup:-not needed}."
    elif git -C "$INSTALL_DIR" merge-base --is-ancestor "$_fetched_commit" "$_installed_commit"; then
      ui_info "This checkout is already ahead of $BOSS_REPO_REF; source left unchanged."
    elif [[ "$REF_EXPLICIT" -eq 1 ]]; then
      die "The requested ref cannot fast-forward this install; existing checkout left unchanged."
    else
      # Default main is not a reason to refuse the tree the operator already has.
      # An explicit --ref still refuses a diverged history so an upgrade cannot
      # silently run the wrong source.
      ui_warn "The requested ref $BOSS_REPO_REF has diverged from this checkout; source left unchanged."
    fi
  else
    _local_ref=""
    if git -C "$INSTALL_DIR" rev-parse --verify --quiet "${BOSS_REPO_REF}^{commit}" >/dev/null; then
      _local_ref="$(git -C "$INSTALL_DIR" rev-parse "${BOSS_REPO_REF}^{commit}")"
    fi
    if [[ -n "$_local_ref" ]] && {
         [[ "$_installed_commit" == "$_local_ref" ]] ||
         git -C "$INSTALL_DIR" merge-base --is-ancestor "$_local_ref" "$_installed_commit";
       }; then
      ui_warn "Could not fetch $BOSS_REPO_REF; using the local checkout at $_installed_commit."
    else
      die "Could not fetch $BOSS_REPO_REF; existing checkout left unchanged."
    fi
  fi
elif [[ -f "$INSTALL_DIR/.boss-shipped-commit" &&
        -f "$INSTALL_DIR/scripts/install/community-compose.yml" ]]; then
  # A tree remote.sh shipped. It copies the commit here, stamps
  # .boss-shipped-commit, and runs this script from inside that directory.
  # The shipped tree is the source. There is nothing to fetch.
  ui_ok "Using the source remote.sh shipped ($(head -c 12 "$INSTALL_DIR/.boss-shipped-commit"))"
elif [[ -d "$INSTALL_DIR" ]]; then
  [[ -z "$(ls -A "$INSTALL_DIR")" ]] ||
    die "$INSTALL_DIR is not empty and is not a Git checkout. Choose --dir; nothing was removed."
  place_fresh_source "$INSTALL_DIR" 1
else
  place_fresh_source "$INSTALL_DIR" 0
fi

if [[ "$BOSS_REPO_REF" =~ ^[0-9a-fA-F]{40}$ ]]; then
  _expected_commit="$(printf '%s' "$BOSS_REPO_REF" | tr '[:upper:]' '[:lower:]')"
  [[ "$(git -C "$INSTALL_DIR" rev-parse HEAD)" == "$_expected_commit" ]] ||
    die 'Installed checkout does not match the requested release commit.'
fi

cd "$INSTALL_DIR"
[[ -f scripts/install/community-compose.yml ]] || die "community-compose.yml missing — is this a BOSS checkout?"
ui_ok "Source ready: $INSTALL_DIR"

# Record the ref this install follows, so a rerun and `boss upgrade` stay on it. Not secret.
# upgrade.sh pins the installer to a commit and names the ref it came from in
# BOSS_RELEASE_REF_NAME, so the record says v1.2, not a bare SHA.
INSTALLED_REF=""
INSTALLED_CHANNEL=""
write_release_state() {
  local ref="$BOSS_REPO_REF" head tmp
  head="$(git -C "$INSTALL_DIR" rev-parse HEAD 2>/dev/null)" || return 0
  if [[ -n "${BOSS_RELEASE_REF_NAME:-}" && "$REF_SOURCE" == explicit &&
        "$ref" =~ ^[0-9a-fA-F]{40}$ ]] && ref_is_valid "$BOSS_RELEASE_REF_NAME"; then
    ref="$BOSS_RELEASE_REF_NAME"
  elif [[ "$REF_SOURCE" == local ]]; then
    ref="$(git -C "$INSTALL_DIR" tag --points-at HEAD 2>/dev/null | pick_release 1 || true)"
    [[ -n "$ref" ]] || ref="$(git -C "$_src_tree" symbolic-ref --short -q HEAD 2>/dev/null || true)"
    ref_is_valid "$ref" || ref="$head"
  fi
  if [[ "$ref" =~ ^v[0-9]+(\.[0-9]+)*(-[0-9A-Za-z.]+)?$ ]]; then
    INSTALLED_CHANNEL="release"
  elif [[ "$ref" =~ ^[0-9a-fA-F]{40}$ ]]; then
    INSTALLED_CHANNEL="pinned"
  else
    INSTALLED_CHANNEL="branch"
  fi
  INSTALLED_REF="$ref"
  tmp="$INSTALL_DIR/$RELEASE_STATE_NAME.writing.$$"
  # The local BOSS self-fix stack (scripts/install/self_fix_installer.py) is kept: boss upgrade
  # and boss update re-apply it after this run (restack), so it is never dropped silently.
  local stack_ref stack_head follow
  stack_ref="$(state_value BOSS_STACK_REF)"
  stack_head="$(state_value BOSS_STACK_HEAD)"
  # The release channel the operator chose (BOSSAPP-895: stable | rc) is kept the same way; a
  # BOSS_CHANNEL in the environment of this run sets it. Unset: no line, as before.
  follow="${BOSS_CHANNEL:-$(state_value BOSS_CHANNEL)}"
  [[ "$follow" == stable || "$follow" == rc ]] || follow=""
  printf '%s\n' \
    "# BOSS install record, written by install.sh. Not secret. Reruns and boss upgrade read it." \
    "BOSS_RELEASE_REF=$ref" \
    "BOSS_RELEASE_CHANNEL=$INSTALLED_CHANNEL" \
    "BOSS_INSTALLED_COMMIT=$head" \
    "BOSS_INSTALLED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    ${stack_ref:+"BOSS_STACK_REF=$stack_ref"} ${stack_head:+"BOSS_STACK_HEAD=$stack_head"} \
    ${follow:+"BOSS_CHANNEL=$follow"} > "$tmp"
  mv -f "$tmp" "$INSTALL_DIR/$RELEASE_STATE_NAME"
  # Keep the record out of `git status` in this checkout. The exported repository has no
  # .gitignore entry for it, so use the checkout's own exclude file; nothing tracked changes.
  # The dirty-checkout checks already ignore untracked files.
  local exclude
  exclude="$(git -C "$INSTALL_DIR" rev-parse --git-path info/exclude 2>/dev/null)" || return 0
  [[ "$exclude" == /* ]] || exclude="$INSTALL_DIR/$exclude"
  if ! grep -qsxF "/$RELEASE_STATE_NAME" "$exclude"; then
    mkdir -p "$(dirname "$exclude")" && printf '/%s\n' "$RELEASE_STATE_NAME" >> "$exclude" || true
  fi
}
write_release_state
[[ -z "$INSTALLED_REF" ]] || ui_ok "Recorded release $INSTALLED_REF ($INSTALLED_CHANNEL) in $RELEASE_STATE_NAME"

# ---- write env -------------------------------------------------------------
ui_step "Writing Community configuration"

ENV_FILE="$INSTALL_DIR/.env"

# RE-RUNNING THE INSTALLER MUST NOT BRICK THE INSTALL.
#
# Everything below writes .env with `cat >`, wholesale, and the credentials above it are
# generated fresh every run. That is correct for a first install and destructive for a second:
# the Postgres ROLE PASSWORD lives in the data volume, which outlives .env. Regenerating it
# left the database expecting the old password and the API presenting a new one, so every
# request that touched the database answered
#
#     FATAL: password authentication failed for user "boss"
#
# while /health still answered 200 — an install that looks up and cannot read a row. Found by
# running the installer twice over the same volume on one VM.
#
# The API key is preserved for a smaller reason: anything an operator saved, scripted or put in
# a tunnel command keeps working across a re-run instead of silently 401-ing.
#
# THE REWRITE STILL DELETES EVERYTHING ELSE. The database password was the first thing a
# second run destroyed, because Postgres keeps it in the volume. The secret store is the same
# shape and was not covered: INFISICAL_ENCRYPTION_KEY and BOSS_INFISICAL_TOKEN live only in
# this file. Deleting them and generating a new encryption key (the block below this write
# does that whenever the line is absent) makes the Infisical database in that same volume
# unreadable, and the token cannot be issued again. Model keys go the same way: a remote
# update runs `-y --skip-model-key`, so the heredoc writes OPENAI_API_KEY= blank.
# restore_preserved_env.sh puts those lines back. It runs on a temp file, and the live .env
# is replaced only after that succeeds, so a failure leaves the previous credentials in place.
_ENV_SNAPSHOT=""
_install_claimed=""
if [ -f "$ENV_FILE" ]; then
  if grep -qs '^BOSS_BIND_ADDRESS=0.0.0.0$' "$ENV_FILE"; then
    ui_warn "Moving this install's API and web bind back to loopback; use an SSH tunnel or HTTPS reverse proxy."
  fi
  _existing() { grep -E "^$1=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2-; }
  # Both are required and never regenerated: a new database password locks the install out of
  # its own data. A key that is absent or present but empty is the same broken .env.
  _required() {
    local value
    value="$(_existing "$1")" && [ -n "$value" ] ||
      die "Existing .env is missing $1. Restore the complete .env from this install's private backup. For a fresh install choose an empty install directory."
    printf '%s' "$value"
  }
  _keep_db="$(_required BOSS_DB_PASSWORD)" || exit 1
  _install_claimed="$(_existing BOSS_INSTALL_CLAIMED || true)"
  if [ "$_install_claimed" = "1" ]; then
    # BOSSAPP-1536: a claimed install scrubbed its long-lived static BOSS_API_KEY from .env;
    # keep it absent instead of regenerating a new Owner-equivalent key.
    _keep_api="$(_existing BOSS_API_KEY || true)"
    BOSS_API_KEY="$_keep_api"
  else
    _keep_api="$(_required BOSS_API_KEY)" || exit 1
  fi
  _keep_worker="$(_existing BOSS_WORKER_API_KEY || true)"
  if [ -n "$_keep_worker" ]; then BOSS_WORKER_API_KEY="$_keep_worker"; fi
  _keep_kg="$(_existing BOSS_KG_MCP_HTTP_TOKEN || true)"
  if [ -n "$_keep_kg" ]; then BOSS_KG_MCP_HTTP_TOKEN="$_keep_kg"; fi
  # NEVER REPLACED once written: secrets in the database were encrypted with it.
  _keep_kms="$(_existing BOSS_KMS_MASTER_KEY || true)"
  if [ -n "$_keep_kms" ]; then BOSS_KMS_MASTER_KEY="$_keep_kms"; fi
  _keep_install_id="$(_existing BOSS_INSTALL_ID || true)"
  if [ -n "$_keep_install_id" ]; then BOSS_INSTALL_ID="$_keep_install_id"; fi
  if [ -n "$_keep_db" ]; then
    BOSS_DB_PASSWORD="$_keep_db"
    ui_info "Reusing the existing database password — the data volume already expects it"
  fi
  if [ -n "$_keep_api" ]; then
    BOSS_API_KEY="$_keep_api"
    ui_info "Reusing the existing API key — saved keys keep working"
  fi
  _ENV_SNAPSHOT="$INSTALL_DIR/.env.previous.$$"
  cp -p "$ENV_FILE" "$_ENV_SNAPSHOT"
  chmod 600 "$_ENV_SNAPSHOT"
fi

# A bare host or host:port is accepted and completed, because "boss.example.internal" is what
# someone types and "http://boss.example.internal:8000" is what the browser needs.
if [ -n "$PUBLIC_URL" ]; then
  case "$PUBLIC_URL" in
    http://*|https://*) PUBLIC_API_URL="$PUBLIC_URL" ;;
    *:*)                PUBLIC_API_URL="http://$PUBLIC_URL" ;;
    *)                  PUBLIC_API_URL="http://$PUBLIC_URL:${API_PORT}" ;;
  esac
else
  PUBLIC_API_URL="http://127.0.0.1:${API_PORT}"
fi

# THIS INSTALL'S COMPOSE PROJECT AND boss COMMAND DIRECTORY, KEPT IN ITS OWN .env (stranger test,
# rc10.27). A side-by-side install sets COMPOSE_PROJECT_NAME (and BOSS_BIN_DIR) once, when it is
# installed; `boss`, upgrades and reruns then read them from here. Before, nothing saved the
# name, so any later `boss` command run without exporting it acted on the FIRST install
# (boss-community): its containers, its volumes, its database. Order: what this run was given,
# then what this install already recorded, then the default.
_saved_project=""; _saved_bin_dir=""
if [ -f "$ENV_FILE" ]; then
  _saved_project="$(grep -E '^COMPOSE_PROJECT_NAME=' "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  _saved_bin_dir="$(grep -E '^BOSS_BIN_DIR=' "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- || true)"
fi
COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-${_saved_project:-boss-community}}"
[[ "$COMPOSE_PROJECT_NAME" =~ ^[a-z0-9][a-z0-9_-]{0,62}$ ]] ||
  die "COMPOSE_PROJECT_NAME must be lowercase letters, digits, '-' or '_' (got: $COMPOSE_PROJECT_NAME)"
BOSS_BIN_DIR="${BOSS_BIN_DIR:-$_saved_bin_dir}"
# The previews port too (a second install must not collide with the first one's 3001): kept
# when given once, so a later `boss update` does not fall back to the default.
_saved_preview_port=""
[ ! -f "$ENV_FILE" ] || _saved_preview_port="$(grep -E '^BOSS_PREVIEW_PORT=' "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- || true)"
# API worker processes (apps/api/serve.py): `auto` is the host's cores. The API serves with ONE until
# every piece of state it keeps in memory has moved to the database (BOSSAPP-1640); an operator's
# own value survives a reinstall.
_saved_api_workers=""
[ ! -f "$ENV_FILE" ] || _saved_api_workers="$(grep -E '^BOSS_API_WORKERS=' "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- || true)"
BOSS_API_WORKERS="${BOSS_API_WORKERS:-${_saved_api_workers:-auto}}"
PREVIEW_PORT="${BOSS_PREVIEW_PORT:-$_saved_preview_port}"
[[ -z "$PREVIEW_PORT" || "$PREVIEW_PORT" =~ ^[0-9]{1,5}$ ]] || die "BOSS_PREVIEW_PORT must be a port number"
case "$BOSS_BIN_DIR" in *$'\n'*|*' '*) die "BOSS_BIN_DIR must be a path without spaces" ;; esac

# THE OUTBOUND PROXY is BOSS_UPSTREAM_PROXY, set explicitly. The shell's HTTPS_PROXY is used only
# when the operator asks (--use-shell-proxy, or BOSS_USE_SHELL_PROXY=1): a developer's or VPN's
# proxy in the shell must never be written over a saved company proxy on upgrade, or route a
# stock install's containers through it. One with a login in it is never saved: a credential in
# .env would reach every container's environment. A loopback proxy is refused later (finalize):
# no container can reach the host's 127.0.0.1.
if [ -z "${BOSS_UPSTREAM_PROXY:-}" ] && [ "${BOSS_USE_SHELL_PROXY:-0}" = 1 ]; then
  _shell_proxy="${HTTPS_PROXY:-${https_proxy:-}}"
  if [ -z "$_shell_proxy" ]; then
    ui_warn "--use-shell-proxy: this shell exports no HTTPS_PROXY; nothing to save."
  else
    case "$_shell_proxy" in
      *@*) ui_warn "Your shell's HTTPS_PROXY holds a user name or password; BOSS will not save it. Run a local authenticating proxy (cntlm, px) and set BOSS_UPSTREAM_PROXY to it. See docs/community/ENTERPRISE_NETWORK.md." ;;
      *) BOSS_UPSTREAM_PROXY="$_shell_proxy"
         BOSS_UPSTREAM_NO_PROXY="${BOSS_UPSTREAM_NO_PROXY:-${NO_PROXY:-${no_proxy:-}}}"
         ui_info "Using this shell's HTTPS_PROXY for BOSS's containers (BOSS_UPSTREAM_PROXY)" ;;
    esac
  fi
fi
# The Docker context is remembered so `boss` reaches the same daemon later (Colima beside Docker
# Desktop: without it, a lifecycle command run without DOCKER_CONTEXT acts on the other one).
BOSS_DOCKER_CONTEXT="${BOSS_DOCKER_CONTEXT:-${DOCKER_CONTEXT:-}}"
# BOSS_EGRESS_CONNECT_ALLOW used to REPLACE the fence's built-in host list; it now adds to it. An
# install that set it to narrow the fence keeps that fence: enterprise_network.py finalize (below,
# and in remote.sh update) writes BOSS_EGRESS_CONNECT_DEFAULTS=off from the previous .env.

# THE WORKER'S MEMORY FOLLOWS "AGENTS AT ONCE" (BOSSAPP-1512). A workflow's parallel agent steps
# run in the worker container, and a CLI brain is ~300 MB there, so a fixed 512m held about one.
# The one derivation (scripts/install/worker_mem_limit.sh, shared with every path that recreates
# the worker): its profile in host_sizing.py (768m / 3g / 8g on 8 / 16 / 32 GB), measured on the
# Docker this run resolved. An operator's value, exported or already in .env, is kept. Docker's
# memory unreadable: the line is left empty (compose's 512m); the next update fills it.
# The LAST line, as compose reads it (the helper appends; an operator's later edit wins).
BOSS_WORKER_MEM_LIMIT="${BOSS_WORKER_MEM_LIMIT:-}"
if [ -f scripts/install/worker_mem_limit.sh ]; then
  # shellcheck source=scripts/install/worker_mem_limit.sh
  . scripts/install/worker_mem_limit.sh
  if [ -z "${BOSS_WORKER_MEM_LIMIT:-}" ] && [ -f "$ENV_FILE" ]; then
    BOSS_WORKER_MEM_LIMIT="$(boss_worker_mem_limit_in "$ENV_FILE")"
  fi
  if [ -z "${BOSS_WORKER_MEM_LIMIT:-}" ]; then
    BOSS_WORKER_MEM_LIMIT="$(BOSS_DOCKER_CMD="${DOCKER[*]}" boss_worker_mem_limit_derive)"
  fi
elif [ -z "${BOSS_WORKER_MEM_LIMIT:-}" ] && [ -f "$ENV_FILE" ]; then
  BOSS_WORKER_MEM_LIMIT="$(grep -E '^[[:space:]]*(export[[:space:]]+)?BOSS_WORKER_MEM_LIMIT=' "$ENV_FILE" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
fi

_new_env="$INSTALL_DIR/.env.writing.$$"
if [ "$INSTALL_TIER_EXPLICIT" != "1" ] && [ -z "$INSTALL_TIER" ]; then
  INSTALL_TIER="$(default_install_tier "$CONSOLE_ORIGIN" "$(uname -s 2>/dev/null || echo unknown)")"
fi
# WINDOWS: chmod 600 means nothing to NTFS. Create the file empty and give it an owner-only ACL
# (scripts/install/windows_acl.py) BEFORE any secret is written into it.
if [ "$OS" = Windows ]; then
  : > "$_new_env"
  python3 "$INSTALL_DIR/scripts/install/windows_acl.py" secure "$_new_env" >/dev/null || {
    rm -f "$_new_env"
    die "could not make $_new_env private (owner-only NTFS permissions); the reason is above. Nothing was changed."
  }
fi
cat > "$_new_env" <<EOF
# BOSS Community — generated by install.sh $(date -u +%Y-%m-%dT%H:%MZ)
# Keep this file private. Do not commit.

BOSS_EDITION=community
# ---- Enterprise network (docs/community/ENTERPRISE_NETWORK.md). All optional; empty keeps the
# public registries, no proxy and the system CAs. A value exported when the installer runs
# replaces the saved one; a run that exports nothing keeps it. Never a credential in a URL.
# The company's root CA (PEM, absolute path): trusted by image builds and by every container.
BOSS_EXTRA_CA_FILE=${BOSS_EXTRA_CA_FILE:-${BOSS_BUILD_CA_FILE:-}}
BOSS_NPM_REGISTRY=${BOSS_NPM_REGISTRY:-}
BOSS_NPM_CREDENTIAL_REF=${BOSS_NPM_CREDENTIAL_REF:-}
BOSS_BUILD_NPMRC_FILE=${BOSS_BUILD_NPMRC_FILE:-}
BOSS_PIP_INDEX_URL=${BOSS_PIP_INDEX_URL:-}
BOSS_PIP_CREDENTIAL_REF=${BOSS_PIP_CREDENTIAL_REF:-}
BOSS_BUILD_PIP_CONF_FILE=${BOSS_BUILD_PIP_CONF_FILE:-}
BOSS_GOPROXY=${BOSS_GOPROXY:-}
BOSS_GOSUMDB=${BOSS_GOSUMDB:-}
BOSS_GONOSUMDB=${BOSS_GONOSUMDB:-}
BOSS_MAVEN_MIRROR=${BOSS_MAVEN_MIRROR:-}
BOSS_MAVEN_CREDENTIAL_REF=${BOSS_MAVEN_CREDENTIAL_REF:-}
BOSS_PLAYWRIGHT_DOWNLOAD_HOST=${BOSS_PLAYWRIGHT_DOWNLOAD_HOST:-}
BOSS_TOOLCHAIN_MIRROR_URL=${BOSS_TOOLCHAIN_MIRROR_URL:-}
BOSS_GITHUB_WEB_URL=${BOSS_GITHUB_WEB_URL:-}
BOSS_GITHUB_API_URL=${BOSS_GITHUB_API_URL:-}
BOSS_GITHUB_GIT_URL=${BOSS_GITHUB_GIT_URL:-}
BOSS_GITLAB_BASE_URL=${BOSS_GITLAB_BASE_URL:-}
BOSS_GITLAB_REPOS=${BOSS_GITLAB_REPOS:-}
BOSS_UPSTREAM_PROXY=${BOSS_UPSTREAM_PROXY:-}
BOSS_UPSTREAM_HTTP_PROXY=${BOSS_UPSTREAM_HTTP_PROXY:-}
BOSS_UPSTREAM_NO_PROXY=${BOSS_UPSTREAM_NO_PROXY:-}
# The sandbox fence: hosts ADDED to its built-in list (host, *.suffix, host:port); on/off for
# that built-in list; internal registries allowed on a private address (exact host[:port]).
BOSS_EGRESS_CONNECT_ALLOW=${BOSS_EGRESS_CONNECT_ALLOW:-}
BOSS_EGRESS_CONNECT_DEFAULTS=${BOSS_EGRESS_CONNECT_DEFAULTS:-}
BOSS_EGRESS_PRIVATE_ALLOW=${BOSS_EGRESS_PRIVATE_ALLOW:-}
# The Docker context this install was made with (Colima, a remote engine); \`boss\` uses it.
BOSS_DOCKER_CONTEXT=${BOSS_DOCKER_CONTEXT:-}
# ---- end enterprise network
# This install's Compose project: boss, upgrades and reruns act on it (a second install on this
# machine has its own name, so it never touches this one's containers or volumes).
COMPOSE_PROJECT_NAME=${COMPOSE_PROJECT_NAME}
# Where this install's \`boss\` command lives; empty means the default (~/.local/bin).
BOSS_BIN_DIR=${BOSS_BIN_DIR}
BOSS_REQUIRE_API_AUTH=true
BOSS_WORKER_EPHEMERAL_CREDENTIALS=true
${BOSS_API_KEY:+BOSS_API_KEY=${BOSS_API_KEY}}
${BOSS_WORKER_API_KEY:+BOSS_WORKER_API_KEY=${BOSS_WORKER_API_KEY}}
${BOSS_API_KEY:+BOSS_API_KEYS=${BOSS_API_KEY}${BOSS_WORKER_API_KEY:+,${BOSS_WORKER_API_KEY}}}
${BOSS_API_KEY:+BOSS_API_KEY_PRINCIPALS=${BOSS_API_KEY}:ceo${BOSS_WORKER_API_KEY:+,${BOSS_WORKER_API_KEY}:system}}
${_install_claimed:+BOSS_INSTALL_CLAIMED=${_install_claimed}}
BOSS_WORKER_PRINCIPAL=system
BOSS_DB_PASSWORD=${BOSS_DB_PASSWORD}
BOSS_CONSOLE_SESSION_SECRET=${BOSS_CONSOLE_SESSION_SECRET}
BOSS_KG_MCP_HTTP_TOKEN=${BOSS_KG_MCP_HTTP_TOKEN}
BOSS_KMS_MASTER_KEY=${BOSS_KMS_MASTER_KEY}
BOSS_INSTALL_ID=${BOSS_INSTALL_ID}
BOSS_DEFAULT_ORG_ID=org_boss
BOSS_DEFAULT_WORKSPACE_ID=ws_boss
BOSS_DEFAULT_PROJECT_ID=boss-dogfood
BOSS_API_PORT=${API_PORT}
BOSS_API_BIND=${API_BIND}
BOSS_WEB_PORT=${WEB_PORT}
# Where previews open; empty means 3001.
BOSS_PREVIEW_PORT=${PREVIEW_PORT}
BOSS_API_WORKERS=${BOSS_API_WORKERS}
BOSS_POSTGRES_PORT=${PG_PORT}
BOSS_COMMUNITY_WEB_ENABLED=${WITH_WEB}
# The bundled Prometheus and Grafana (with Mission Control); empty when it is skipped.
BOSS_GRAFANA_PORT=${GRAFANA_PORT}
BOSS_MONITORING_PROMETHEUS_URL=${MON_PROMETHEUS_URL}
BOSS_MONITORING_GRAFANA_URL=${MON_GRAFANA_URL}
BOSS_MONITORING_GRAFANA_PUBLIC_URL=${MON_GRAFANA_PUBLIC_URL}
# BOSS's own /metrics for the bundled Prometheus to scrape; empty (off) without it.
BOSS_METRICS_PORT=${MON_METRICS_PORT}
BOSS_METRICS_HOST=${MON_METRICS_HOST}
# The local test inbox (Mailpit): empty unless the operator opted in with --with-mailpit.
BOSS_MAILPIT_PORT=${MAILPIT_PORT}
BOSS_EMAIL_DEV_INBOX_OPTED_IN=${WITH_MAILPIT}
BOSS_EMAIL_DEV_INBOX=${MAIL_DEV_INBOX}
BOSS_EMAIL_DEV_INBOX_URL=${MAIL_DEV_INBOX_URL}
BOSS_COMMUNITY_SECRET_STORE=${SECRET_STORE}
BOSS_BIND_ADDRESS=${BIND_ADDRESS}
BOSS_CONSOLE_PUBLIC_ORIGIN=${CONSOLE_ORIGIN}
# Built-in TLS (docs/community/tls.md): empty is off. internal = Caddy's local CA; files = yours.
BOSS_TLS=${TLS_MODE}
BOSS_TLS_CERT_FILE=${TLS_CERT}
BOSS_TLS_KEY_FILE=${TLS_KEY}
BOSS_TLS_BIND=${TLS_BIND}
BOSS_TLS_API_PORT=${TLS_API_PORT}
# dev | prod (BOSSAPP-1441): development acts and logs; production asks before deploys and merges.
BOSS_INSTALL_TIER=${INSTALL_TIER}
# The worker container's memory cap; its thinking agents are admitted against it (BOSSAPP-1512).
BOSS_WORKER_MEM_LIMIT=${BOSS_WORKER_MEM_LIMIT}
NEXT_PUBLIC_BOSS_API_URL=${PUBLIC_API_URL}
NEXT_PUBLIC_BOSS_PROJECT_ID=boss-dogfood

# BYOK — your keys (Community never requires BOSS Cloud)
OPENAI_API_KEY=${OPENAI_KEY}
OPENAI_BASE_URL=
OPENAI_MODEL=gpt-4o-mini
ANTHROPIC_API_KEY=${ANTHROPIC_KEY}
GOOGLE_API_KEY=${GOOGLE_KEY}
XAI_API_KEY=${XAI_KEY}
OPENROUTER_API_KEY=${OPENROUTER_KEY}
BOSS_GITHUB_TOKEN=${GITHUB_TOKEN}
# This installer source is not the operator's webhook repository. Leave the
# legacy default-project GitHub route unbound until explicitly configured.
BOSS_GITHUB_OWNER=
BOSS_GITHUB_REPO=

# Leave unset for pure Community independence
BOSS_ACCOUNT_CONNECT_URL=
EOF
chmod 600 "$_new_env"
if [ -n "${_ENV_SNAPSHOT:-}" ]; then
  if [ ! -f "$INSTALL_DIR/scripts/install/restore_preserved_env.sh" ]; then
    rm -f "$_new_env"
    die "scripts/install/restore_preserved_env.sh is missing — left the existing $ENV_FILE unchanged"
  fi
  if ! BOSS_PUBLIC_URL_EXPLICIT="$PUBLIC_URL_EXPLICIT" \
      BOSS_CONSOLE_ORIGIN_EXPLICIT="$CONSOLE_ORIGIN_EXPLICIT" \
      BOSS_API_BIND_EXPLICIT="$API_BIND_EXPLICIT" \
      BOSS_TLS_EXPLICIT="$TLS_EXPLICIT" \
      BOSS_INSTALL_TIER_EXPLICIT="$INSTALL_TIER_EXPLICIT" \
      BOSS_API_PORT_EXPLICIT="$API_PORT_EXPLICIT" \
      BOSS_WEB_PORT_EXPLICIT="$WEB_PORT_EXPLICIT" \
      BOSS_POSTGRES_PORT_EXPLICIT="$PG_PORT_EXPLICIT" \
      sh "$INSTALL_DIR/scripts/install/restore_preserved_env.sh" "$_ENV_SNAPSHOT" "$_new_env" </dev/null; then
    rm -f "$_new_env"
    die "could not carry credentials forward — left the existing $ENV_FILE unchanged (copy at $_ENV_SNAPSHOT)"
  fi
  rm -f "$_ENV_SNAPSHOT"
  _ENV_SNAPSHOT=""
  ui_info "Carried existing credentials forward — a re-run must not strand them"
fi
if [ ! -f "$INSTALL_DIR/scripts/install/reconcile_api_credentials.py" ]; then
  rm -f "$_new_env"
  die "scripts/install/reconcile_api_credentials.py is missing — left the existing $ENV_FILE unchanged"
fi
if ! python3 "$INSTALL_DIR/scripts/install/reconcile_api_credentials.py" "$_new_env" </dev/null; then
  rm -f "$_new_env"
  die "could not bind separate owner and worker keys — left the existing $ENV_FILE unchanged"
fi
# THE ENTERPRISE NETWORK BLOCK IS CHECKED BEFORE IT IS SAVED (engine/boss_engine/services/
# enterprise_network.py, run by path: standard library only). A registry URL carrying a
# credential would otherwise be baked into every image's history; a CA file holding a private key
# is refused. It also writes the containers' copy of the CA. Messages name the setting, never
# the value.
if [ ! -f "$INSTALL_DIR/engine/boss_engine/services/enterprise_network.py" ]; then
  rm -f "$_new_env"
  die "engine/boss_engine/services/enterprise_network.py is missing — left the existing $ENV_FILE unchanged"
fi
# One finalize for every lifecycle path (remote.sh update runs the same): it also keeps a narrowed
# sandbox fence narrow (--previous: the live .env, not yet replaced) and writes .boss/extra-ca.pem,
# which compose mounts with create_host_path: false. "recreate-ca-mount" means it replaced a
# directory Docker had made there: those containers are force-recreated after the start below.
if ! _finalize_out="$(python3 "$INSTALL_DIR/engine/boss_engine/services/enterprise_network.py" finalize "$_new_env" --previous "$ENV_FILE" </dev/null)"; then
  rm -f "$_new_env"
  die "stopped on the enterprise network problem above — fix it (export the corrected value, edit $ENV_FILE, or run the command it names) and run this again. Nothing was changed."
fi
_RECREATE_CA_MOUNT=0
case "$_finalize_out" in *recreate-ca-mount*) _RECREATE_CA_MOUNT=1 ;; esac
if [ -f "$ENV_FILE" ] && ! grep -qE '^BOSS_EGRESS_CONNECT_DEFAULTS=.+' "$ENV_FILE" &&
   grep -qE '^BOSS_EGRESS_CONNECT_DEFAULTS=off$' "$_new_env"; then
  ui_info "Kept your sandbox fence list as it was (BOSS_EGRESS_CONNECT_DEFAULTS=off). BOSS_EGRESS_CONNECT_ALLOW now ADDS to the built-in hosts; set BOSS_EGRESS_CONNECT_DEFAULTS=on in $ENV_FILE to use that."
fi
mv "$_new_env" "$ENV_FILE"
chmod 600 "$ENV_FILE"
# WINDOWS: the helpers above (restore_preserved_env.sh, reconcile_api_credentials.py) rewrite the
# file through a temporary + rename, which drops the ACL set before the first write; set it
# again, then check it is what console_password.py and backups will accept.
if [ "$OS" = Windows ]; then
  python3 "$INSTALL_DIR/scripts/install/windows_acl.py" secure "$ENV_FILE" >/dev/null ||
    die "could not make $ENV_FILE private (owner-only NTFS permissions); the reason is above."
  python3 "$INSTALL_DIR/scripts/install/windows_acl.py" check "$ENV_FILE" >/dev/null ||
    die "$ENV_FILE is not private (owner-only NTFS permissions); the reason is above."
fi
ui_ok "Wrote $ENV_FILE (mode 600)"

# EVERY CONTAINER'S MEMORY CAP (Phase 0b-B): scripts/install/host_mem_limits.sh appends the cap
# of each container .env does not cap yet (host_sizing.py: 8 / 16 / 32 GB profiles, the API gets
# what is left), keeping an operator's value. A machine too small to build on is said here, in
# the same words as the System Doctor, and BOSS still installs: packs and apps run.
if [ -f scripts/install/host_mem_limits.sh ]; then
  BOSS_DOCKER_CMD="${DOCKER[*]}" bash scripts/install/host_mem_limits.sh "$ENV_FILE" </dev/null 2>/dev/null || true
  # shellcheck source=scripts/install/host_mem_limits.sh
  _mem_verdict="$( . scripts/install/host_mem_limits.sh && BOSS_DOCKER_CMD="${DOCKER[*]}" boss_host_mem_verdict "$ENV_FILE" 2>/dev/null || true)"
  case "${_mem_verdict%%$'\t'*}" in
    ok) ui_info "${_mem_verdict#*$'\t'}" ;;
    run-only|too-small) ui_warn "${_mem_verdict#*$'\t'}" ;;
  esac
fi

# The preserved .env may hold ports from a previous run. Keep probes and printed URLs on
# the same ports Compose will use; never source a credential file as shell code.
env_value() { grep -m 1 "^$1=" "$ENV_FILE" | cut -d= -f2-; }
API_PORT="$(env_value BOSS_API_PORT)"
WEB_PORT="$(env_value BOSS_WEB_PORT)"
PG_PORT="$(env_value BOSS_POSTGRES_PORT)"
PUBLIC_API_URL="$(env_value NEXT_PUBLIC_BOSS_API_URL)"
API_BIND="$(env_value BOSS_API_BIND)"
CONSOLE_ORIGIN="$(env_value BOSS_CONSOLE_PUBLIC_ORIGIN)"
API_URL="$(local_api_url "$API_BIND" "$API_PORT")"
# TLS as this install will run it (this run's flags, or what the previous .env held). A setting
# the proxy cannot serve stops here, before any container starts.
TLS_STATE=off
if [[ -f scripts/install/tls_proxy.py ]]; then
  TLS_STATE="$(python3 scripts/install/tls_proxy.py check "$ENV_FILE" </dev/null)" ||
    die "fix the BOSS_TLS settings in $ENV_FILE (above), or rerun with --no-tls"
fi
if [[ "$TLS_STATE" != off && "$WITH_WEB" -ne 1 ]]; then
  ui_warn "TLS is on but Mission Control is skipped (--no-web): only the API's HTTPS port answers."
fi
# A listener published beyond loopback in plain HTTP is allowed (the operator may run their own
# TLS proxy) but never silent. The same check runs on every upgrade (it runs this installer)
# and in \`boss doctor\`.
if [[ -f scripts/install/tls_proxy.py ]]; then
  while IFS= read -r _tls_warn; do
    [[ -z "$_tls_warn" ]] || ui_warn "$_tls_warn"
  done < <(python3 scripts/install/tls_proxy.py warn-binds "$ENV_FILE" </dev/null 2>/dev/null || true)
  unset _tls_warn
fi

# Local helper for humans. BOSS_API_URL is the address that answers on this machine.
cat > "$INSTALL_DIR/boss-community.env.sh" <<EOF
# Source me:  source $INSTALL_DIR/boss-community.env.sh
export BOSS_API_URL="${API_URL}"
export BOSS_API_KEY="${BOSS_API_KEY}"
export BOSS_PROJECT_ID="boss-dogfood"
export BOSS_EDITION="community"
EOF
chmod 600 "$INSTALL_DIR/boss-community.env.sh"

# ---- build & start ---------------------------------------------------------
# THE TWO KEYS INFISICAL REFUSES TO START WITHOUT.
#
# scripts/install/gen_infisical_keys.sh has existed since the secret store was bundled and
# nothing called it, so every fresh install died here:
#
#   error while interpolating services.infisical.environment.AUTH_SECRET:
#   required variable INFISICAL_AUTH_SECRET is missing a value
#
# They have no defaults on purpose — a shipped default encryption key is the same key on every
# installation that forgot to change it — so they are generated per install, once. Regenerating
# ENCRYPTION_KEY would strand every secret already stored under the old one, which is why the
# generator refuses when the value is already there.
if ! grep -qs '^INFISICAL_ENCRYPTION_KEY=' "$ENV_FILE"; then
  if [ -x "$INSTALL_DIR/scripts/install/gen_infisical_keys.sh" ]; then
    sh "$INSTALL_DIR/scripts/install/gen_infisical_keys.sh" "$ENV_FILE" </dev/null >/dev/null 2>&1 \
      && ui_ok "Generated the secret-store keys (back up $ENV_FILE — they are unrecoverable)"
  else
    { echo "INFISICAL_ENCRYPTION_KEY=$(openssl rand -hex 16)"
      echo "INFISICAL_AUTH_SECRET=$(openssl rand -base64 32)"; } >> "$ENV_FILE"
    ui_ok "Generated the secret-store keys (back up $ENV_FILE — they are unrecoverable)"
  fi
fi

# ---- network preflight ----------------------------------------------------
# Two failures that otherwise surface only deep into the image build: a TLS-intercepting gateway
# BOSS has no CA for, and a Docker credential helper that is configured but missing.
[ -f "$INSTALL_DIR/scripts/install/network_preflight.sh" ] ||
  die "scripts/install/network_preflight.sh is missing from $INSTALL_DIR; fetch the source again"
# shellcheck disable=SC1091
. "$INSTALL_DIR/scripts/install/network_preflight.sh"
CURRENT_STEP="Checking the network for the image build"
boss_docker_credential_helper_check || die "Fix the Docker credential helper above, then run the same command again."
_tls_targets=()
while IFS= read -r _t; do [ -z "$_t" ] || _tls_targets+=("$_t"); done < <(python3 - "$ENV_FILE" <<'PY'
import sys
from urllib.parse import urlsplit
env = {}
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.rstrip("\n").split("=", 1)
        env.setdefault(k.strip(), v.strip())
hosts = []
for key, default in (("BOSS_NPM_REGISTRY", "registry.npmjs.org"), ("BOSS_PIP_INDEX_URL", "pypi.org")):
    value = env.get(key, "")
    parts = urlsplit(value) if value else None
    hosts.append(f"{parts.hostname}:{parts.port or 443}" if parts and parts.hostname else default)
hosts.append("registry-1.docker.io")
print("\n".join(dict.fromkeys(hosts)))
PY
)
if ! NO_PROXY="$(env_value BOSS_UPSTREAM_NO_PROXY)" boss_tls_diagnose "$(env_value BOSS_EXTRA_CA_FILE)" \
     "$(env_value BOSS_UPSTREAM_PROXY)" "${_tls_targets[@]}"; then
  if [ "${BOSS_TLS_PREFLIGHT:-}" = warn ]; then
    ui_warn "Continuing (BOSS_TLS_PREFLIGHT=warn): the image build will fail at its first download unless something else trusts this gateway."
  else
    die "Image builds cannot verify these downloads. Set BOSS_EXTRA_CA_FILE as shown above (or BOSS_TLS_PREFLIGHT=warn to try anyway)."
  fi
fi
# Debian's mirror is plain http: it goes through a proxy only when BOSS_UPSTREAM_HTTP_PROXY
# names one, so a proxy-only network passed the TLS check and then failed the build with
# "Unable to locate package gcc" (BOSSAPP-1446).
if ! boss_apt_diagnose "$(env_value BOSS_UPSTREAM_HTTP_PROXY)" "$(env_value BOSS_UPSTREAM_PROXY)"; then
  # A proxy set in Docker's own daemon (Docker Desktop's settings) may carry the build where
  # this machine's direct probe cannot: say so, do not stop.
  _daemon_proxy="$("${DOCKER[@]}" info --format '{{.HTTPProxy}}' 2>/dev/null || true)"
  if [ -n "$_daemon_proxy" ] && [ "${BOSS_APT_PREFLIGHT:-}" != strict ]; then
    ui_warn "Continuing: Docker has its own http proxy configured, which the build may use. If it stops at \"Unable to locate package\", set BOSS_UPSTREAM_HTTP_PROXY as shown above."
  elif [ "${BOSS_APT_PREFLIGHT:-}" = warn ]; then
    ui_warn "Continuing (BOSS_APT_PREFLIGHT=warn): the image build will fail at its first apt-get unless something else reaches Debian's mirror."
  else
    die "Image builds cannot reach Debian's package mirror. Set what is shown above (or BOSS_APT_PREFLIGHT=warn to try anyway)."
  fi
fi
unset _daemon_proxy
ui_ok "Network: Debian's package mirror checked"

ui_step "Building and starting Community stack (this can take several minutes the first time)"
ui_info "Services: Postgres · API · worker$( [[ $WITH_WEB -eq 1 ]] && echo ' · Mission Control' )"

export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-boss-community}"
# The image tag follows this compose project. A second install on the same
# machine must not replace the images this one is running.
export BOSS_COMMUNITY_IMAGE_TAG="${BOSS_COMMUNITY_IMAGE_TAG:-$COMPOSE_PROJECT_NAME}"
# ---- build metadata -------------------------------------------------------
# Describe this installed source, not a caller's stale build environment. This
# identifies a clean Git checkout; it is not a content attestation for an image.
set_build_metadata() {
  local source_root="" source_head="" source_status="" built_at=""
  # The revision is the TRACKED source: an install-local untracked file (a local CA root.crt, a
  # note) never makes it unknown — that silently disabled self-fix ("not built from a git checkout").
  BOSS_SOURCE_SHA=unknown
  BOSS_BUILT_AT=unknown
  if [[ -d "$INSTALL_DIR/.git" || -f "$INSTALL_DIR/.git" ]] &&
     source_root="$(git -C "$INSTALL_DIR" rev-parse --show-toplevel 2>/dev/null)" &&
     [[ "$(cd "$source_root" && pwd -P)" == "$(cd "$INSTALL_DIR" && pwd -P)" ]] &&
     source_head="$(git -C "$INSTALL_DIR" rev-parse --verify HEAD 2>/dev/null)" &&
     [[ "$source_head" =~ ^[0-9a-f]{40}$ ]] &&
     source_status="$(GIT_OPTIONAL_LOCKS=0 git -c core.fsmonitor=false -C "$INSTALL_DIR" status --porcelain --untracked-files=no 2>/dev/null)" &&
     [[ -z "$source_status" ]]; then
    BOSS_SOURCE_SHA="$source_head"
  fi
  # One UTC build-invocation timestamp for all roles, not a completion timestamp.
  if built_at="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null)" &&
     [[ "$built_at" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]; then
    BOSS_BUILT_AT="$built_at"
  fi
  export BOSS_SOURCE_SHA BOSS_BUILT_AT
  if [[ "$BOSS_SOURCE_SHA" == unknown ]]; then
    ui_warn "Build source revision is unknown: a clean Git checkout is required."
  fi
  if [[ "$BOSS_BUILT_AT" == unknown ]]; then
    ui_warn "Build timestamp is unknown: the local UTC clock could not be read."
  fi
}
set_build_metadata
# ---- end build metadata ---------------------------------------------------
# One blocking build per service also serializes image export/load. Compose's
# parallel limit alone does not prevent a single multi-service build from
# exporting several large images at once. Keep normal cache/platform behavior.
# Parse config in memory only: it contains resolved credentials, never log it.
# ---- compose files ---------------------------------------------------------
# THE ONE COMPOSE-FILE RESOLVER (scripts/install/compose_files.sh), shared with boss, upgrade,
# rollback, restore, remote update and the self-fix installer: the base file, plus the engine
# inner-sandbox overlay when .env opts in (BOSS_ENGINE_INNER_SANDBOX; off by default). Relative
# paths: this runs in the install directory. Every compose call below reads it as
# ${COMPOSE_FILES:--f scripts/install/community-compose.yml}, so a block run on its own (tests)
# still has the base file.
_compose_files="-f scripts/install/community-compose.yml"
if [[ -f scripts/install/compose_files.sh ]]; then
  _compose_files="$(bash scripts/install/compose_files.sh . "$ENV_FILE")" ||
    die "BOSS_ENGINE_INNER_SANDBOX in .env is not valid (above); fix it and run the installer again."
fi
COMPOSE_FILES="$(printf '%s' "$_compose_files" | tr '\n' ' ')"
unset _compose_files
# ---- end compose files -----------------------------------------------------
# ---- serial image builds --------------------------------------------------
# shellcheck disable=SC2086
if ! BUILD_SERVICES="$("${COMPOSE[@]}" \
  ${COMPOSE_FILES:--f scripts/install/community-compose.yml} \
  --env-file "$ENV_FILE" \
  $COMPOSE_PROFILES \
  config --format json </dev/null 2>/dev/null | python3 scripts/install/build_order.py $COMPOSE_PROFILES 2>/dev/null)"; then
  die "Could not resolve the selected Compose build services; stopping before image builds. Check the Compose configuration and .env."
fi
# THE BUILD CLIENT GOES THROUGH THE PROXY TOO. BuildKit fetches registry tokens (the
# `# syntax=` frontend, base images) through the CLIENT's session, so the Docker daemon's own
# proxy settings are not enough: on a box whose only way out is BOSS_UPSTREAM_PROXY, the build
# failed at "failed to fetch anonymous token" (enterprise lane, BOSSAPP-1430). Give the build
# command the proxy explicitly; sudo resets the environment, so it goes after sudo.
# BOSS'S OWN BUILDER: with BOSS_BUILDX_BUILDER set, the images build in it (BUILDX_BUILDER), so
# its cache is BOSS's and prune.sh / the steward may clear it (review of the enterprise port).
_BUILD_CMD=("${COMPOSE[@]}")
_up_proxy="" _up_extra="" _up_builder=""
if declare -F env_value >/dev/null; then
  _up_proxy="$(env_value BOSS_UPSTREAM_PROXY || true)"
  _up_extra="$(env_value BOSS_UPSTREAM_NO_PROXY || true)"
  _up_builder="$(env_value BOSS_BUILDX_BUILDER || true)"
fi
if [[ -n "$_up_proxy" || -n "$_up_builder" ]]; then
  _proxy_env=(env)
  if [[ -n "$_up_proxy" ]]; then
    _up_no_proxy="localhost,127.0.0.1"
    [[ -z "$_up_extra" ]] || _up_no_proxy="$_up_no_proxy,$_up_extra"
    _proxy_env+=("HTTPS_PROXY=$_up_proxy" "https_proxy=$_up_proxy" "NO_PROXY=$_up_no_proxy" "no_proxy=$_up_no_proxy")
  fi
  [[ -z "$_up_builder" ]] || _proxy_env+=("BUILDX_BUILDER=$_up_builder")
  if [[ "${COMPOSE[0]}" == sudo ]]; then
    # sudo and its own options (the scoped fallback passes -n), then env, then docker.
    _i=1
    while [[ $_i -lt ${#COMPOSE[@]} && "${COMPOSE[$_i]}" == -* ]]; do _i=$((_i + 1)); done
    _BUILD_CMD=("${COMPOSE[@]:0:$_i}" "${_proxy_env[@]}" "${COMPOSE[@]:$_i}")
    unset _i
  else
    _BUILD_CMD=("${_proxy_env[@]}" "${COMPOSE[@]}")
  fi
  unset _proxy_env _up_no_proxy
fi
unset _up_proxy _up_extra _up_builder
# IMAGES OF ONE FAMILY BUILD TOGETHER (BOSSAPP-1458). The list above is grouped by the stage the
# images grow from (the Python services share python-base; the console is its own), so each family
# builds while its cache is warm. Between families, on a disk under BOSS_DISK_FLOOR_GB free, the
# finished family's build cache is dropped (prune.sh --room --cache-only): a fresh 30 GB box ran out
# of disk with the Python family's cache still held while the console built.
_build_family=""
while IFS=' ' read -r _build_service _next_family; do
  [[ -n "$_build_service" ]] || continue
  if [[ -n "$_build_family" && "$_next_family" != "$_build_family" && -f scripts/install/prune.sh ]]; then
    if _prune_out="$(bash scripts/install/prune.sh --dir "${INSTALL_DIR:-.}" --room --cache-only --yes --install-id "${BOSS_INSTALL_ID:-}" </dev/null 2>&1)"; then
      while IFS= read -r _l; do
        case "$_l" in *"under the"*"floor"*) ui_info "$_l" ;; esac
      done <<< "$_prune_out"
    else
      ui_warn "The build cache could not be trimmed between images; the build continues. If it stops with \"no space left on device\", run: boss prune --yes, then run the installer again."
    fi
    unset _prune_out _l
  fi
  _build_family="$_next_family"
  ui_info "Building $_build_service (one image at a time)"
  # Pass observed metadata as build arguments: sudo may reset exported variables.
  # shellcheck disable=SC2086
  "${_BUILD_CMD[@]}" ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
    $COMPOSE_PROFILES build \
    --build-arg "BOSS_SOURCE_SHA=$BOSS_SOURCE_SHA" \
    --build-arg "BOSS_BUILT_AT=$BOSS_BUILT_AT" "$_build_service" </dev/null
done <<< "$BUILD_SERVICES"
unset _build_family _next_family
# ---- end serial image builds ----------------------------------------------

# A rerun/upgrade may already have a worker polling the old API. Keep it up
# during the image build, then pause it before changing the API or schema.
# On a first install there is no worker to stop.
# shellcheck disable=SC2086
RUNNING_SERVICES="$(${COMPOSE[@]} \
  ${COMPOSE_FILES:--f scripts/install/community-compose.yml} \
  --env-file "$ENV_FILE" \
  $COMPOSE_PROFILES \
  ps --status running --services </dev/null)"
if printf '%s\n' "$RUNNING_SERVICES" | grep -qx worker; then
  ui_info "Pausing the existing worker until the project is seeded"
  # shellcheck disable=SC2086
  ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
    $COMPOSE_PROFILES stop worker </dev/null
fi

# This installer runs under umask 077, so a checkout it cloned is readable only by its owner.
# Postgres reads initdb/ as its own user inside the container, and an unreadable directory
# stops the database on first start. The SQL holds no secrets; .env stays mode 600.
if [[ -d scripts/install/initdb ]]; then
  chmod 755 scripts/install/initdb
  find scripts/install/initdb -type f -name '*.sql' -exec chmod 644 {} +
fi
if [[ -d scripts/install/monitoring ]]; then
  find scripts/install/monitoring -type d -exec chmod 755 {} +
  find scripts/install/monitoring -type f -exec chmod 644 {} +
fi

# BOSS's own source mirror for self-fixes (docs/product/BOSS_FIXES_ITSELF.md §6.1): the
# directory exists before Compose mounts it, so Docker never creates it as root. Nothing in it
# is secret.
mkdir -p .boss/selfsrc && chmod 755 .boss .boss/selfsrc
# Import local code (BOSSAPP-923) reads folders put here, mounted read-only into the API.
mkdir -p .boss/import && chmod 755 .boss/import
# Only sanitized, project-bound workstation inventory is visible to the API.
mkdir -p .boss/mcp-inventory && chmod 711 .boss/mcp-inventory
# >>> self-fix source
# BOSS KNOWS WHERE IT WAS INSTALLED FROM (ENT-REC-54). Every install and upgrade records this
# checkout (path, commit, clean or not, release) in .boss/selfsrc/install.json and mirrors its
# source into .boss/selfsrc/boss.git: offline, from the checkout itself. A self-fix diagnoses
# and patches exactly the code that runs, and an archive install says plainly why it cannot.
# The checkout is never mounted into a container; only the record and the mirror are, read-only.
# Nothing here ever stops the install.
_sfx_rc=0
_sfx_said=""
if command -v python3 >/dev/null 2>&1 && [[ -f scripts/install/self_fix_installer.py ]]; then
  _sfx_said="$(python3 scripts/install/self_fix_installer.py --dir "$PWD" seed </dev/null 2>&1)" ||
    _sfx_rc=$?
else
  _sfx_rc=127
fi
case "$_sfx_rc" in
  0) ui_ok "Self-fix source recorded and mirrored ($(git rev-parse --short=12 HEAD 2>/dev/null))" ;;
  3) ui_info "${_sfx_said:-BOSS was installed from an archive, so it cannot fix itself.}" ;;
  5) ui_info "Self-fix is off on this install, so BOSS's own source was recorded but not mirrored." ;;
  127) ui_warn "python3 is not on this machine, so BOSS cannot record its own source for self-fixes." ;;
  *) ui_warn "Self-fix source mirror was not refreshed; a self-fix may read older code. Run: boss self-fix seed" ;;
esac
if [[ "$_sfx_rc" == 0 ]] && grep -qs '"dirty": true' .boss/selfsrc/install.json; then
  ui_warn "This checkout has uncommitted changes to tracked files, so BOSS cannot fix itself until they are committed or discarded and the installer runs again."
fi
unset _sfx_rc _sfx_said
# <<< self-fix source

# Start only the database and API for bootstrap. A fresh worker cannot poll
# before the default project and its actor memberships exist.
_up_log="$(mktemp)"
# shellcheck disable=SC2086
if ! ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
  $COMPOSE_PROFILES up -d --no-build db api </dev/null 2>&1 | tee "$_up_log"; then
  # A runtime that cannot LOWER a container's OOM score (nested Docker, rootless and hardened
  # setups) refuses to create the services community-compose.yml protects with a negative
  # oom_score_adj. Record the shape in .env — scripts/install/compose_files.sh then overrides
  # the negative values to 0 on this and every later lifecycle command — and try once more.
  if grep -q 'oom_score_adj: Permission denied' "$_up_log" &&
     ! grep -qx 'BOSS_NO_NEGATIVE_OOM=1' "$ENV_FILE"; then
    ui_warn "This machine cannot lower a container's OOM score; BOSS's OOM protection for its own services is reduced (negative oom_score_adj overridden to 0)."
    printf 'BOSS_NO_NEGATIVE_OOM=1\n' >> "$ENV_FILE"
    _compose_files="$(bash scripts/install/compose_files.sh . "$ENV_FILE")" &&
      COMPOSE_FILES="$(printf '%s' "$_compose_files" | tr '\n' ' ')" ||
      die "BOSS_NO_NEGATIVE_OOM was recorded but the compose files could not be re-resolved."
    unset _compose_files
    # shellcheck disable=SC2086
    ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
      $COMPOSE_PROFILES up -d --no-build db api </dev/null
  else
    false
  fi
fi || {
  rm -f "$_up_log"
  ui_err "Database or API did not start."
  ui_info "Recent database and API logs:"
  # shellcheck disable=SC2086
  ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
    $COMPOSE_PROFILES logs --tail 40 db api </dev/null || true
  die "The stack did not start. On Docker Desktop the virtual disk can be full while the host still has free space; the log above names the cause."
}
rm -f "$_up_log"; unset _up_log
ui_ok "Database and API started"

# The store has to be PROVISIONED, not merely running. `infisical bootstrap` returns the
# machine-identity token exactly once, so bootstrap_infisical.sh writes it to .env before doing
# anything else — re-running against an already-bootstrapped instance returns nothing.
if [[ "$SECRET_STORE" == "infisical" ]]; then
  ui_step "Provisioning the secret store"
  # Infisical needs its own services before bootstrap, but the worker must
  # remain stopped until the project seed below has succeeded.
  # shellcheck disable=SC2086
  ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
    $COMPOSE_PROFILES up -d --no-build infisical-redis infisical </dev/null
  if [[ -f "$INSTALL_DIR/scripts/install/bootstrap_infisical.sh" ]]; then
    if COMPOSE_FILE=scripts/install/community-compose.yml \
       BOSS_DOCKER_USE_SUDO="$(if [[ "${DOCKER[0]}" == sudo ]]; then echo 1; else echo 0; fi)" \
       sh "$INSTALL_DIR/scripts/install/bootstrap_infisical.sh" "$ENV_FILE" </dev/null >/dev/null 2>&1; then
      # THE VALUES ARRIVE AFTER THE CONTAINERS DID.
      #
      # bootstrap writes BOSS_INFISICAL_URL / _PROJECT_ID / _TOKEN into .env, and compose reads
      # .env when it CREATES a container. API was created before those values existed, so
      # recreate it. The worker has not started yet and will read them after seeding.
      # shellcheck disable=SC2086
      ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
        $COMPOSE_PROFILES up -d --no-deps --no-build --force-recreate api </dev/null >/dev/null 2>&1 \
        || die "could not restart API with the provisioned secret store; installation is incomplete"
      ui_ok "Secret store provisioned — BOSS will reference credentials rather than hold them"
    else
      die "The selected secret store did not provision. BOSS may be running with database fallback; installation is incomplete. Retry: sh scripts/install/bootstrap_infisical.sh $ENV_FILE"
    fi
  else
    die "bootstrap_infisical.sh is missing; selected secret store cannot be provisioned"
  fi
fi

# ---- wait health -----------------------------------------------------------
ui_step "Waiting for API health"

# Keep the existing 60-attempt / three-minute wait, including time spent in curl.
# A listener that accepts TCP but never answers must not hold the installer forever.
wait_for_api_health() {
  local budget="${1:-180}" started=$SECONDS attempts=0
  local deadline=$((started + budget)) remaining request_seconds sleep_seconds i
  for i in $(seq 1 60); do
    remaining=$((deadline - SECONDS))
    [[ "$remaining" -gt 0 ]] || break
    attempts=$i
    request_seconds=5
    [[ "$remaining" -ge "$request_seconds" ]] || request_seconds=$remaining
    if curl -fsS --connect-timeout 2 --max-time "$request_seconds" \
      "${API_URL}/health" >/dev/null 2>&1; then
      return 0
    fi
    remaining=$((deadline - SECONDS))
    [[ "$remaining" -gt 0 ]] || break
    sleep_seconds=3
    [[ "$remaining" -ge "$sleep_seconds" ]] || sleep_seconds=$remaining
    sleep "$sleep_seconds"
    if [[ $((i % 5)) -eq 0 ]]; then
      ui_info "still waiting… (${i}/60; $((SECONDS - started))s/${budget}s)"
    fi
  done
  ui_err "API did not become healthy after ${attempts} attempts ($((SECONDS - started))s; limit ${budget}s). Health requests time out after at most 5s. Check ${API_URL}/health and whether another service is using its port."
  return 1
}

if ! wait_for_api_health; then
  ui_info "Recent API and database logs:"
  # shellcheck disable=SC2086
  ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
    $COMPOSE_PROFILES logs --tail 40 api db </dev/null || true
  exit 1
fi
ui_ok "API healthy at ${API_URL}/health"

# ---- seed ------------------------------------------------------------------
ui_step "Seeding Community project (roles, packs, demo project)"
SEED_ERR="$(mktemp)"
set +e
${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" exec -T api \
  python -c "from boss_engine.bootstrap import seed; seed()" </dev/null 2>"$SEED_ERR"
SEED_RC=$?
set -e
if [[ "$SEED_RC" -ne 0 ]]; then
  ui_warn "Seed returned $SEED_RC — trying alternate entrypoint"
  ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" exec -T api \
    python -m boss_engine.bootstrap </dev/null 2>>"$SEED_ERR" ||
    die "Seed failed. API may be up but the project is not ready; see $SEED_ERR."
else
  ui_ok "Database seeded (project boss-dogfood)"
fi
rm -f "$SEED_ERR"

# Install the one hardware agent on this computer, then record that machine as
# the default local place. The agent program is scripts/install/node_agent.sh.
# A missing script is not installed, and the local place is not marked ready.
# A present script must exit 0 before that row is written. No socket, SSH, or
# provider call is made by the place record itself.
_place_project="$(env_value BOSS_DEFAULT_PROJECT_ID)"
_place_agent_state="absent"
if [[ -z "${_place_project}" ]]; then
  ui_info "No project id yet; the local place will be recorded on first project use."
elif [[ ! -f "$INSTALL_DIR/scripts/install/node_agent.sh" ]]; then
  ui_warn "scripts/install/node_agent.sh is missing. The local hardware agent is absent, so the local place was not marked ready."
else
  # The agent refuses to install with an empty project id. The id is the
  # project this installer just seeded, not a value from the shell environment.
  if BOSS_PROJECT_ID="${_place_project}" \
      bash "$INSTALL_DIR/scripts/install/node_agent.sh" --local </dev/null; then
    _place_agent_state="installed"
  else
    ui_warn "Hardware agent did not install. The local machine was not recorded."
  fi
fi
if [[ -n "${_place_project}" && "${_place_agent_state}" == "installed" ]]; then
  _place_host="$(hostname 2>/dev/null || printf '%s' localhost)"
  _place_arch="$(uname -m 2>/dev/null || printf '%s' unknown)"
  _place_os="$(uname -s 2>/dev/null || printf '%s' unknown)"
  ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" exec -T \
    -e "BOSS_PLACE_PROJECT_ID=${_place_project}" \
    -e "BOSS_PLACE_HOSTNAME=${_place_host}" \
    -e "BOSS_PLACE_ARCH=${_place_arch}" \
    -e "BOSS_PLACE_OS=${_place_os}" \
    -e "BOSS_PLACE_ACTOR=community-installer" \
    -e "BOSS_PLACE_AGENT_STATE=installed" \
    api python scripts/install/ensure_local_place.py </dev/null \
    || ui_warn "Local place was not recorded. It will be recorded on first project use."
fi

# Start the worker and optional console only after the project and actors are
# available. The same order applies to a first install, rerun, and upgrade.
if [[ "$WITH_WEB" -eq 1 ]] && port_in_use "$GRAFANA_PORT" && \
   ! "${DOCKER[@]}" ps --format '{{.Names}}' 2>/dev/null | grep -q 'grafana'; then
  ui_warn "Port $GRAFANA_PORT is already in use — set BOSS_GRAFANA_PORT to another port and re-run if Grafana does not start."
fi
# shellcheck disable=SC2086
${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
  $COMPOSE_PROFILES up -d --no-build </dev/null
# The CA mount source was a directory and is now a file: a container created over the directory
# fails its next restart, so recreate the running ones that mount it, now.
if [[ "${_RECREATE_CA_MOUNT:-0}" -eq 1 ]]; then
  # shellcheck disable=SC2086
  _ca_running="$(${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
    $COMPOSE_PROFILES ps --status running --services </dev/null | grep -xE 'api|worker|runner|egress|model-gateway|mcp-tools|kg-mcp' | tr '\n' ' ' || true)"
  if [[ -n "$_ca_running" ]]; then
    # shellcheck disable=SC2086
    ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
      $COMPOSE_PROFILES up -d --no-deps --no-build --force-recreate $_ca_running </dev/null
  fi
fi
if [[ "$WITH_WEB" -eq 0 ]]; then
  # Switching an existing install to headless must stop a previously running
  # console. Compose does not stop services omitted from the active profile.
  ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} --env-file "$ENV_FILE" \
    --profile web stop web </dev/null
fi
ui_ok "Containers started"
# THE BUILD RUNNER (docs/community/BUILD_RUNNER.md): builds run there, apart from the api, so this
# install or upgrade never ends one. Started here, or swapped to the new image once its builds are
# done (scripts/install/build_runner.sh); a failure only means builds run in the api meanwhile.
# shellcheck disable=SC2086
if ! bash scripts/install/build_runner.sh swap -- ${COMPOSE[@]} ${COMPOSE_FILES:--f scripts/install/community-compose.yml} \
    --env-file "$ENV_FILE" $COMPOSE_PROFILES; then
  ui_warn "The build runner did not start; builds run inside the api until it does (docs/community/BUILD_RUNNER.md)."
fi

# ---- post checks -----------------------------------------------------------
ui_step "Verifying Community independence"

# The check authenticates with the host tools' key (BOSS_HOST_API_KEY, a service account that
# does not retire), never the shared BOSS_API_KEY: Identity retires that key 30 days after its
# first use, and every upgrade and rollback of an older install then died here with HTTP 401.
bash "$INSTALL_DIR/scripts/install/post_check.sh" --dir "$INSTALL_DIR" --api-url "$API_URL" \
  --project boss-dogfood -- "${COMPOSE[@]}" </dev/null ||
  die "BOSS was started but is not ready; the reason is above."
# Every later call from this installer uses the same key (the shared one only on an API too old
# to issue a host key), and the helper file for humans carries it.
CHECK_KEY="$(env_value BOSS_HOST_API_KEY || true)"
CHECK_KEY="${CHECK_KEY:-$BOSS_API_KEY}"
cat > "$INSTALL_DIR/boss-community.env.sh" <<EOF
# Source me:  source $INSTALL_DIR/boss-community.env.sh
export BOSS_API_URL="${API_URL}"
export BOSS_API_KEY="${CHECK_KEY}"
export BOSS_PROJECT_ID="boss-dogfood"
export BOSS_EDITION="community"
EOF
chmod 600 "$INSTALL_DIR/boss-community.env.sh"

# ---- room to work after the build (BOSSAPP-1447) -------------------------
# The image build leaves its cache behind: on a 30 GB box a first install kept ~4 GB of it and
# left 5 GB free. The same retention every upgrade runs (prune.sh): old BOSS tags go, the cache is
# capped, and on a small Docker disk it is trimmed to keep BOSS_DISK_FLOOR_GB free. Best effort.
if [[ -f "$INSTALL_DIR/scripts/install/prune.sh" ]]; then
  _prune_ok=1
  _prune_out="$(bash "$INSTALL_DIR/scripts/install/prune.sh" --dir "$INSTALL_DIR" --room --yes --install-id "${BOSS_INSTALL_ID:-}" </dev/null 2>&1)" || _prune_ok=0
  # Docker's own before/after reading of the build cache, whichever way it went (ENT-DISK-02).
  while IFS= read -r _l; do
    case "$_l" in *"build cache"*|*"could not be measured"*|"prune: "*) ui_info "$_l" ;; esac
  done <<< "$_prune_out"
  if [[ "$_prune_ok" -eq 1 ]]; then
    ui_ok "Old images pruned; build cache within its cap"
  else
    ui_warn "Pruning did not finish (see above); run: boss prune --yes"
  fi
  unset _prune_out _prune_ok _l
fi

# >>> self-fix installer enrolment
# BOSS-SIDE FIXES GET FULL CONTROL ON A DEVELOPMENT INSTALL (ENT-REC-54). The person who ran this
# installer on their own development machine also gets the host self-installer: its own key
# (sys_self_installer, 0600, never printed) and `boss self-fix watch` as a user service, so a BOSS
# fix that was approved, or decided under dev autonomy, installs without anyone at a terminal.
# It installs only what a decision approved, and never a fix that changes what this host runs.
# ONCE: only a host never set up (no key file, no service file). A removed service, a revoked
# key, or BOSS_SELF_FIX_INSTALLER=off (remembered in .boss/self-installer.off) is a person's
# choice no later run undoes; `boss self-fix enable` does. A production install, a root shell,
# CI, an install BOSS cannot fix (archive, no mirror) or BOSS_SELF_FIX=off leave it to a person.
# Nothing here ever stops the install.
_sfx_off=0
for _v in "${BOSS_SELF_FIX:-}" "$(env_value BOSS_SELF_FIX || true)"; do
  case "$(printf '%s' "$_v" | tr '[:upper:]' '[:lower:]')" in off|false|0|no|disabled|disable|none) _sfx_off=1 ;; esac
done
case "$(printf '%s' "${BOSS_SELF_FIX_INSTALLER:-}" | tr '[:upper:]' '[:lower:]')" in
  off|false|0|no|disabled|disable|none)
    _sfx_off=1
    mkdir -p .boss && printf 'BOSS_SELF_FIX_INSTALLER=off at an install. `boss self-fix enable` turns it back on.\n' > .boss/self-installer.off ;;
esac
if [[ "${INSTALL_TIER:-}" == dev && -f .boss/selfsrc/boss.git/HEAD && "$(id -u)" != 0 &&
      -z "${CI:-}" && "$_sfx_off" == 0 ]] && command -v python3 >/dev/null 2>&1; then
  _sfx_rc=0
  _sfx_said="$(BOSS_SELF_FIX_DOCKER="${DOCKER[*]}" BOSS_SELF_FIX_API="$API_URL" \
    python3 scripts/install/self_fix_installer.py --dir "$INSTALL_DIR" enable --auto </dev/null 2>&1)" ||
    _sfx_rc=$?
  case "$_sfx_rc" in
    0) ui_ok "Self-installer enrolled: BOSS installs its own fixes on this development machine" ;;
    4) : ;;
    *) ui_warn "The self-installer was not set up (${_sfx_said##*$'\n'}). BOSS still works; run: boss self-fix enable" ;;
  esac
  unset _sfx_said _sfx_rc
fi
unset _sfx_off _v
# <<< self-fix installer enrolment

# ---- models and subscriptions already on this machine ----------------------
# Finding is read only and prints found / not found, never a value. Exported API keys were
# already saved above. Nothing is copied from a login found here: Codex, Claude Code and Grok
# Build sign in inside the BOSS container, Ollama is connected, and the offers when no model
# is usable are made, all by the Models step below, which is this install's own `boss connect`.
# THE COMMAND EVERY MODEL HINT NAMES. The boss command is installed later; hints name the one
# this install will get: a chosen BOSS_BIN_DIR's launcher (a second install), the helper's path
# when plain boss runs another install, else plain boss (stranger test r3).
_hint_boss="boss"
[[ -z "${BOSS_BIN_DIR:-}" ]] || _hint_boss="${BOSS_BIN_DIR%/}/boss"
_other_boss="$(command -v boss 2>/dev/null || true)"
if [[ "$INSTALL_BOSS_COMMAND" -ne 1 ]] || { [[ -z "${BOSS_BIN_DIR:-}" && -n "$_other_boss" ]] &&
     ! grep -qsF "BOSS_INSTALL_DIR_DEFAULT=$(printf '%q' "$(cd "$INSTALL_DIR" && pwd -P)")" "$_other_boss"; }; then
  _hint_boss="bash $INSTALL_DIR/scripts/install/boss.sh"
fi
MODEL_NOTES=()
_found=""
if [[ "$AUTO_DISCOVER" -eq 1 && -f scripts/install/discover_models.py ]]; then
  ui_step "Looking for models and subscriptions on this machine (read only)"
  _found="$(mktemp)"
  # A rerun after the installer moved Ollama to the Docker bridge looks where .env says it is.
  _ollama_url="$(grep -m 1 '^BOSS_OLLAMA_URL=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
  # A reinstall after a purge: an earlier install bound Ollama with BOSS's own systemd drop-in.
  if [[ -z "$_ollama_url" ]]; then
    _ollama_hostport="$(sed -n 's/^Environment="OLLAMA_HOST=\([0-9.]*:[0-9]*\)"$/\1/p' \
      "${BOSS_OLLAMA_DROPIN_DIR:-/etc/systemd/system/ollama.service.d}/boss-docker-bridge.conf" 2>/dev/null | head -n 1 || true)"
    [[ -z "$_ollama_hostport" ]] || _ollama_url="http://$_ollama_hostport"
  fi
  if BOSS_OLLAMA_URL="${_ollama_url:-${BOSS_OLLAMA_URL:-}}" python3 scripts/install/discover_models.py --summary "$_found" </dev/null; then
    :
  else
    ui_warn "Model discovery did not finish; nothing was connected. Retry later: $_hint_boss connect"
    rm -f "$_found"
    _found=""
  fi
fi

# BOSS is already up here, so nothing below `die`s: a subscription that does not connect is
# reported with its reason and the next step, and the install still finishes.
if [[ "$DISCOVER_SUBSCRIPTIONS" -eq 1 ]]; then
  ui_step "Checking coding subscription connections"
  _subscriptions() {
    BOSS_API_KEY="$CHECK_KEY" python3 scripts/install/coding_subscriptions.py --api-url "$API_URL" "$@" </dev/null
  }
  _claude_ok=1
  if [[ "$CONNECT_CLAUDE" -eq 1 || "$CONNECT_CLAUDE_LOCAL" -eq 1 ]]; then
    if [[ -n "$(env_value ANTHROPIC_API_KEY)" ]]; then
      ui_err "Claude Code not connected: .env holds ANTHROPIC_API_KEY, which headless work would use instead of the subscription. Remove it from .env, then: $_hint_boss connect claude"
      MODEL_NOTES+=("✗ Claude Code not connected: remove ANTHROPIC_API_KEY from .env, then $_hint_boss connect claude")
      _claude_ok=0
    elif [[ -n "$(env_value CLAUDE_CODE_OAUTH_TOKEN)" ]]; then
      ui_err "Claude Code not connected: .env holds a legacy CLAUDE_CODE_OAUTH_TOKEN. Remove it from .env, then: $_hint_boss connect claude"
      MODEL_NOTES+=("✗ Claude Code not connected: remove CLAUDE_CODE_OAUTH_TOKEN from .env, then $_hint_boss connect claude")
      _claude_ok=0
    fi
  fi
  if [[ "$CONNECT_CODEX$CONNECT_CLAUDE$CONNECT_CLAUDE_LOCAL$CONNECT_GROK_LOCAL" == 0000 ]]; then
    _subscriptions || ui_warn "Coding CLI discovery did not finish; BOSS is running."
  fi
  if [[ "$CONNECT_CLAUDE_LOCAL" -eq 1 && "$_claude_ok" -eq 1 ]]; then
    if _subscriptions --connect-claude-local; then MODEL_NOTES+=("✓ Claude Code connected")
    else MODEL_NOTES+=("✗ Claude Code not connected: $_hint_boss connect claude"); fi
  fi
  if [[ "$CONNECT_GROK_LOCAL" -eq 1 ]]; then
    if _subscriptions --connect-grok-local; then MODEL_NOTES+=("✓ Grok Build connected")
    else MODEL_NOTES+=("✗ Grok Build not connected: $_hint_boss connect grok"); fi
  fi
  # --connect-codex / --connect-claude: the provider's own login inside BOSS, then the proof.
  # The flag is the consent. The link needs a person, so without a terminal the installer
  # only says what to run (with --yes at a terminal, the person is there and it signs in).
  for _sub in codex claude; do
    case "$_sub" in
      codex) [[ "$CONNECT_CODEX" -eq 1 ]] || continue; _label=Codex ;;
      claude) [[ "$CONNECT_CLAUDE" -eq 1 && "$_claude_ok" -eq 1 ]] || continue; _label="Claude Code" ;;
    esac
    if ! (: </dev/tty) 2>/dev/null; then
      ui_info "$_label signs in inside BOSS through its own login, which needs a person at a terminal. Next: $_hint_boss connect $_sub"
      MODEL_NOTES+=("… $_label not signed in yet: $_hint_boss connect $_sub")
      continue
    fi
    _rc=0
    _subscriptions --sign-in "$_sub" || _rc=$?
    case "$_rc" in
      0) MODEL_NOTES+=("✓ $_label signed in inside BOSS and connected") ;;
      2) MODEL_NOTES+=("… $_label not signed in yet: $_hint_boss connect $_sub") ;;
      *) ui_err "$_label was not connected; the reason is above. BOSS is running. Retry: $_hint_boss connect $_sub"
         MODEL_NOTES+=("✗ $_label not connected: $_hint_boss connect $_sub") ;;
    esac
  done
fi

# ---- the Models step -------------------------------------------------------
# Detect, connect what was found (with the consent rules above), and when no model is usable
# offer to sign in to a subscription or set up a free local model. This is `boss connect`, so
# a later `boss connect` repeats exactly this step. --yes asks nothing; it installs Ollama
# only with --install-ollama.
if [[ -f "$INSTALL_DIR/scripts/install/boss.sh" ]] &&
   [[ ( "$AUTO_DISCOVER" -eq 1 && -n "$_found" ) || "$INSTALL_OLLAMA" -eq 1 ]]; then
  ui_step "Models"
  _models_args=(--dir "$INSTALL_DIR" connect --from-installer)
  [[ -z "$_found" ]] || _models_args+=(--found "$_found")
  [[ "$CONNECT_FOUND" -eq 0 ]] || _models_args+=(--connect-found)
  [[ "$NONINTERACTIVE" -eq 0 ]] || _models_args+=(--no-questions)
  [[ "$INSTALL_OLLAMA" -eq 0 ]] || _models_args+=(--install-ollama)
  [[ -z "$LOCAL_MODEL" ]] || _models_args+=(--local-model "$LOCAL_MODEL")
  [[ "$NO_LOCAL_MODEL" -eq 0 ]] || _models_args+=(--no-local-model)
  [[ "$REBIND_OLLAMA" -eq 0 ]] || _models_args+=(--rebind-ollama)
  BOSS_HINT_COMMAND="$_hint_boss" bash "$INSTALL_DIR/scripts/install/boss.sh" "${_models_args[@]}" ||
    ui_warn "The Models step did not finish; BOSS is running. Retry: $_hint_boss connect"
fi
[[ -z "$_found" ]] || rm -f "$_found"

set +e
PROV_CODE="$(printf 'Authorization: Bearer %s\n' "$CHECK_KEY" | curl -sS -o /dev/null -w '%{http_code}' \
  -H @- "${API_URL}/v1/providers?project_id=boss-dogfood" 2>/dev/null || echo 000)"
set -e
if [[ "$PROV_CODE" == "200" ]]; then
  ui_ok "ProviderOps surface reachable (Community kernel)"
else
  ui_warn "Providers probe HTTP $PROV_CODE"
fi

# ---- the boss command ------------------------------------------------------
# A small launcher on PATH that remembers this install directory and runs
# scripts/install/boss.sh from it, so `boss upgrade` always uses the installed release's
# helper. ~/.local/bin needs no sudo. /usr/local/bin is used only when it is already
# writable and ~/.local/bin is not on PATH. Another program's `boss` is never replaced.
BOSS_COMMAND=""
BOSS_COMMAND_MARKER="# BOSS Community command (generated by install.sh)"
install_boss_command() {
  local bin_dir="${BOSS_BIN_DIR:-}" target tmp previous resolved _bin_dir_given="${BOSS_BIN_DIR:-}"
  if [[ ! -f "$INSTALL_DIR/scripts/install/boss.sh" ]]; then
    ui_info "This release has no boss command; use the scripts in $INSTALL_DIR/scripts/install."
    return 0
  fi
  if [[ -z "$bin_dir" ]]; then
    bin_dir="$HOME/.local/bin"
    if [[ ":$PATH:" != *":$HOME/.local/bin:"* && -d /usr/local/bin && -w /usr/local/bin &&
          ":$PATH:" == *":/usr/local/bin:"* ]]; then
      bin_dir="/usr/local/bin"
    fi
  fi
  target="$bin_dir/boss"
  if [[ -e "$target" || -L "$target" ]] && ! grep -qsF "$BOSS_COMMAND_MARKER" "$target"; then
    ui_warn "$target belongs to another program; left it alone. Use: bash $INSTALL_DIR/scripts/install/boss.sh"
    BOSS_COMMAND="bash $INSTALL_DIR/scripts/install/boss.sh"
    return 0
  fi
  previous="$(grep -m 1 '^BOSS_INSTALL_DIR_DEFAULT=' "$target" 2>/dev/null | cut -d= -f2- || true)"
  # The resolved path, so `boss uninstall --purge` can tell this launcher belongs to its install.
  resolved="$(cd "$INSTALL_DIR" && pwd -P)"
  # A SECOND INSTALL NEVER TAKES OVER THE FIRST ONE'S `boss`: while that launcher points at
  # another install that still exists, it is left alone unless BOSS_BIN_DIR was chosen for this
  # one (scripts/install/README.md, "Two installs on one machine").
  local previous_dir=""
  # The launcher stores the path %q-quoted; a plain path reads back as itself (anything with
  # quoting in it is simply not compared, never evaluated).
  [[ "$previous" == *[\\\'\"\$\`]* ]] || previous_dir="$previous"
  if [[ -z "$_bin_dir_given" && -n "$previous_dir" && "$previous_dir" != "$resolved" &&
        "$previous_dir" != "$INSTALL_DIR" && -f "$previous_dir/scripts/install/boss.sh" ]]; then
    ui_warn "$target runs the install at $previous_dir; left it alone. For this install use: bash $INSTALL_DIR/scripts/install/boss.sh (or rerun with BOSS_BIN_DIR=<dir> for its own boss command)"
    BOSS_COMMAND="bash $INSTALL_DIR/scripts/install/boss.sh"
    return 0
  fi
  mkdir -p "$bin_dir" || { ui_warn "Could not create $bin_dir; the boss command was not installed."; return 0; }
  tmp="$bin_dir/.boss.writing.$$"
  {
    printf '%s\n' '#!/usr/bin/env bash' "$BOSS_COMMAND_MARKER"
    printf '%s\n' '# Runs the lifecycle helper of one install. Rerunning the installer rewrites this file.'
    printf 'BOSS_INSTALL_DIR_DEFAULT=%q\n' "$resolved"
    # THIS LAUNCHER RUNS ITS OWN INSTALL (stranger test r2): an exported BOSS_INSTALL_DIR, set
    # for another install on the same machine, made a second install's `boss` act on the first.
    # Another install is picked only explicitly: `boss --dir PATH`.
    printf '%s\n' '# Always this install; `boss --dir PATH` picks another one explicitly.' \
      'export BOSS_INSTALL_DIR="$BOSS_INSTALL_DIR_DEFAULT"' \
      'export BOSS_LAUNCHER="${BASH_SOURCE[0]}"' \
      'helper="$BOSS_INSTALL_DIR/scripts/install/boss.sh"' \
      '[[ -f "$helper" ]] || { echo "boss: no BOSS install at $BOSS_INSTALL_DIR" >&2; exit 1; }' \
      'exec bash "$helper" "$@"'
  } > "$tmp" || { rm -f "$tmp"; ui_warn "Could not write $target; the boss command was not installed."; return 0; }
  chmod 755 "$tmp"
  mv -f "$tmp" "$target"
  # WINDOWS: PowerShell and cmd.exe cannot run a bash script, so boss.cmd beside it runs the
  # launcher with Git for Windows' bash. Same marker; rewritten on every run like the launcher.
  if [[ "$OS" == Windows ]]; then
    local cmd_target="$bin_dir/boss.cmd" git_bash
    git_bash="${BOSS_WINDOWS_BASH:-C:\\Program Files\\Git\\bin\\bash.exe}"
    if [[ -e "$cmd_target" ]] && ! grep -qsF "$BOSS_COMMAND_MARKER" "$cmd_target"; then
      ui_warn "$cmd_target belongs to another program; left it alone."
    else
      printf '%s\r\n' '@echo off' \
        "rem $BOSS_COMMAND_MARKER" \
        'rem Runs the boss command from PowerShell or cmd.exe. Rerunning the installer rewrites this file.' \
        "\"$git_bash\" \"$(cygpath -u "$target")\" %*" > "$cmd_target" ||
        ui_warn "Could not write $cmd_target; run boss from Git Bash instead."
    fi
  fi
  if [[ -n "$previous" && "$previous" != "$(printf '%q' "$resolved")" &&
        "$previous" != "$(printf '%q' "$INSTALL_DIR")" ]]; then
    ui_info "boss now manages $INSTALL_DIR (it pointed at another install before)."
  fi
  if [[ ":$PATH:" == *":$bin_dir:"* ]]; then
    BOSS_COMMAND="boss"
    ui_ok "Installed the boss command: $target"
  else
    BOSS_COMMAND="$target"
    ui_ok "Installed the boss command: $target"
    # A SECOND INSTALL'S bin dir never goes on PATH for every shell: plain `boss` would then run
    # this install in every later shell and no longer the first one (stranger test r2,
    # 2026-11-17). It is run by its full path; only a lone install is offered the PATH line.
    local other_boss=""
    other_boss="$(command -v boss 2>/dev/null || true)"
    [[ -n "$other_boss" ]] || { [[ -f "$HOME/.local/bin/boss" ]] && other_boss="$HOME/.local/bin/boss"; }
    if [[ -n "$other_boss" && "$other_boss" != "$target" ]] && grep -qsF "$BOSS_COMMAND_MARKER" "$other_boss"; then
      ui_info "Run this install by its full path: $target. Plain boss ($other_boss) keeps running your other install."
    elif [[ "$OS" == Windows ]]; then
      BOSS_COMMAND="$(cygpath -w "$bin_dir/boss.cmd")"
      ui_info "install.ps1 puts $(cygpath -w "$bin_dir") on your user PATH; until a new terminal opens, run $BOSS_COMMAND"
    else
      ui_info "Add it to PATH for new shells: echo 'export PATH=\"$bin_dir:\$PATH\"' >> ~/.profile"
    fi
  fi
}
if [[ "$INSTALL_BOSS_COMMAND" -eq 1 ]]; then
  ui_step "Installing the boss command"
  install_boss_command
fi
B="${BOSS_COMMAND:-bash $INSTALL_DIR/scripts/install/boss.sh}"
[[ -f "$INSTALL_DIR/scripts/install/boss.sh" || -n "$BOSS_COMMAND" ]] || B=""
CURRENT_STEP=""

# ---- success card ----------------------------------------------------------
echo ""
echo -e "${GREEN}${BOLD}────────────────────────────────────────────────────────${NC}"
echo -e "${GREEN}${BOLD}  ✓ BOSS Community is running.${NC}"
echo -e "${GREEN}${BOLD}────────────────────────────────────────────────────────${NC}"
echo ""
# THE CLAIM COMES FIRST (stranger test, rc10.27): a fresh BOSS has no Owner, and the console
# only says "run boss identity setup-link" until someone claims it. So the card leads with that
# step, then Setup (paste a GitHub token, connect a model, open a first pull request). The words
# come from scripts/install/next_step.sh, which `boss open` and `boss doctor` print too.
CLAIM_STATUS=""
if [[ -f "$INSTALL_DIR/scripts/install/boss.sh" ]]; then
  CLAIM_STATUS="$(bash "$INSTALL_DIR/scripts/install/boss.sh" --dir "$INSTALL_DIR" identity claim-status \
    2>/dev/null </dev/null | tail -n 1 || true)"
fi
if [[ "$WITH_WEB" -eq 1 ]]; then
  if [[ -n "$CONSOLE_ORIGIN" ]]; then
    _setup_url="${CONSOLE_ORIGIN%/}/?area=setup"
  else
    # The install's bound origin (a rerun of an install claimed on 127.0.0.1 stays there), else
    # localhost, the host the claim link prints: a passkey and a session made on one do not exist
    # on the other (stranger test r3). One rule, in boss.sh console_base.
    _console_base=""
    if [[ -f "$INSTALL_DIR/scripts/install/boss.sh" ]]; then
      _console_base="$(bash "$INSTALL_DIR/scripts/install/boss.sh" --dir "$INSTALL_DIR" identity console-url \
        2>/dev/null </dev/null | tail -n 1 || true)"
    fi
    [[ "$_console_base" =~ ^https?://[^[:space:]/]+$ ]] || _console_base="http://localhost:${WEB_PORT}"
    _setup_url="${_console_base}/?area=setup"
  fi
  if [[ -f "$INSTALL_DIR/scripts/install/next_step.sh" ]]; then
    bash "$INSTALL_DIR/scripts/install/next_step.sh" --claim "$CLAIM_STATUS" --setup-url "$_setup_url" \
      --boss "${B:-boss}" --origin "$CONSOLE_ORIGIN"
  else
    echo -e "  ${BOLD}Finish setup${NC}     ${_setup_url}"
  fi
  echo ""
fi
[[ -z "$INSTALLED_REF" ]] || echo -e "  ${BOLD}Release${NC}          ${INSTALLED_REF} (${INSTALLED_CHANNEL}; reruns and upgrades stay on it)"
# One row per model source: connected, found but not connected, or not found, with the command
# that fixes it. Read from BOSS and this machine now, not from what this run happened to do.
_model_rows=""
if [[ -f "$INSTALL_DIR/scripts/install/boss.sh" ]]; then
  # Each row's fix names THIS install's command ($B), never plain boss on a second install.
  _model_rows="$(BOSS_HINT_COMMAND="${B:-}" bash "$INSTALL_DIR/scripts/install/boss.sh" --dir "$INSTALL_DIR" connect --summary 2>/dev/null </dev/null || true)"
fi
if [[ -n "$_model_rows" || "${#MODEL_NOTES[@]}" -gt 0 ]]; then
  echo -e "  ${BOLD}Models${NC}"
  [[ -z "$_model_rows" ]] || printf '%s\n' "$_model_rows"
  for _note in ${MODEL_NOTES[@]+"${MODEL_NOTES[@]}"}; do
    echo "    $_note"
  done
else
  echo -e "  ${BOLD}Models${NC}           none yet. Model calls fail closed until one is connected${B:+: $B connect}"
fi
# The repository is connected in the console, not here; say which, or that it is still to do.
_repo_row=""
if [[ -f "$INSTALL_DIR/scripts/install/setup_state.py" ]]; then
  _repo_row="$(BOSS_API_URL="$API_URL" BOSS_API_KEY="$CHECK_KEY" \
    python3 "$INSTALL_DIR/scripts/install/setup_state.py" repository 2>/dev/null </dev/null || true)"
fi
if [[ -z "$_repo_row" || "$_repo_row" == "not connected" ]]; then
  echo -e "  ${BOLD}Repository${NC}       not connected — connect it in the console"
else
  echo -e "  ${BOLD}Repository${NC}       ${_repo_row}"
fi
echo ""
echo -e "  ${BOLD}API${NC}              ${API_URL}"
if [[ "$API_BIND" != "127.0.0.1" ]]; then
  echo -e "  ${BOLD}API bind${NC}         ${API_BIND}"
fi
echo -e "  ${BOLD}Health${NC}           ${API_URL}/health"
if [[ "$WITH_WEB" -eq 1 && -n "$CONSOLE_ORIGIN" && "$TLS_STATE" != off ]]; then
  echo -e "  ${BOLD}Console origin${NC}   ${CONSOLE_ORIGIN}  (BOSS's TLS proxy, ${TLS_STATE} certificate)"
  [[ "$TLS_STATE" != internal ]] ||
    echo -e "  ${MUTED}Browsers warn until they trust the proxy's local root: docs/community/tls.md#trust-the-local-certificate${NC}"
elif [[ "$WITH_WEB" -eq 1 && -n "$CONSOLE_ORIGIN" ]]; then
  echo -e "  ${BOLD}Console origin${NC}   ${CONSOLE_ORIGIN}"
  echo -e "  ${MUTED}It answers only after a TLS proxy on this machine forwards to 127.0.0.1:${WEB_PORT} and overwrites Host, X-Forwarded-Host, and X-Forwarded-Proto.${NC}"
fi
echo -e "  ${BOLD}Project${NC}          boss-dogfood"
echo -e "  ${BOLD}API key${NC}          (in $ENV_FILE — not printed)"
echo -e "  ${BOLD}Install dir${NC}      $INSTALL_DIR"
echo ""
if [[ -n "$B" ]]; then
  echo -e "${BOLD}Next${NC}"
  echo ""
  [[ "$WITH_WEB" -ne 1 || "$CLAIM_STATUS" == claimed* ]] ||
    echo "  $B identity setup-link   # first: a one-hour link to claim this BOSS"
  echo "  $B open        # finish setup in the console"
  echo "  $B doctor      # check the install can do its job"
  echo "  $B status      # release, services, health"
  echo "  $B connect     # connect models and subscriptions found later"
  echo "  $B upgrade     # back up, then move to the newest release"
  echo "  $B uninstall   # stop BOSS and keep data"
  echo ""
fi
# METATRON (MT-11): the terminal is the Rust `metatron` binary. Install it from the GitHub
# release now (SHA-256 checked against SHA256SUMS; build attestation verified with gh when gh is
# available). BOSS_METATRON_RELEASE_URL points it at a mirror; BOSS_METATRON_SKIP_INSTALL=1 skips
# it. Best effort: `boss metatron` installs it on first use when this did not.
if [[ -z "${BOSS_METATRON_SKIP_INSTALL:-}" && -f "$INSTALL_DIR/metatron/scripts/install-metatron.sh" ]]; then
  bash "$INSTALL_DIR/metatron/scripts/install-metatron.sh" \
    --bin-dir "${BOSS_METATRON_BIN_DIR:-$INSTALL_DIR/bin}" </dev/null ||
    echo "Metatron was not installed now; it installs on first use of: ${B:-bash $INSTALL_DIR/scripts/install/boss.sh} metatron" >&2
fi
echo -e "${BOLD}On this machine${NC}"
echo ""
echo "  # Terminal on this machine"
if [[ -n "$B" ]]; then
  echo "  $B metatron"
else
  echo "  cd $INSTALL_DIR && make metatron"
fi
echo ""
# VOLUME LABELS (BOSSAPP-1193): an upgrade started by a pre-#131 upgrade.sh never reaches the
# relabel a current upgrade.sh runs after this installer. The containers are already up (above),
# so the services have moved onto the labelled volumes. The steward removes the retired,
# unlabelled ones when no container uses them. It never stops a service and never touches a
# data volume. Best effort: a failure here does not fail the install.
if [[ -f "$INSTALL_DIR/scripts/install/steward.py" ]] && command -v python3 >/dev/null 2>&1 &&
   grep -q -- '--relabel-volumes' "$INSTALL_DIR/scripts/install/steward.py"; then
  python3 "$INSTALL_DIR/scripts/install/steward.py" --install-dir "$INSTALL_DIR" --relabel-volumes </dev/null ||
    echo 'BOSS volume labels were not checked; the Infra Agent lists any it cannot judge.' >&2
fi
echo "  # CLI on this machine"
echo "  source $INSTALL_DIR/boss-community.env.sh"
echo ""
echo -e "${MUTED}Docs: https://github.com/seanventures/boss#readme${NC}"
echo -e "${MUTED}Features: docs/community/FEATURES.md${NC}"
echo -e "${MUTED}Model paths: docs/community/MODEL_CONNECTIONS.md${NC}"
echo -e "${MUTED}Everything runs on this machine. No cloud account is needed.${NC}"
echo ""
