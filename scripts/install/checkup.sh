#!/usr/bin/env bash
# Windows (Git Bash with Docker Desktop): the host shims. No-op elsewhere. scripts/install/windows/env.sh
case "$(uname -s 2>/dev/null)" in MINGW*|MSYS*|CYGWIN*|Windows)
  _bw_env="$(dirname "${BASH_SOURCE[0]:-$0}")/windows/env.sh"; [ ! -f "$_bw_env" ] || . "$_bw_env"; unset _bw_env ;; esac
# BOSS checkup — is this install actually able to do its job?
#
# WHY THIS EXISTS. Everything it checks was already knowable, and answering "is my install
# healthy" still meant reading container logs, querying Postgres by hand, and knowing which of
# four endpoints to trust. Every check below is one that has actually failed here:
#
#   containers   a stack that is "up" with one service quietly restarting
#   API          reachable from the machine, which is not the same as reachable from a browser
#   browser URL  compiled into the web bundle at BUILD time — 127.0.0.1 on a server means
#                every preview link points at the operator's own laptop
#   models       connected AND with capacity; an exhausted subscription looks connected
#   chat         a model that answers, which is the difference between configured and working
#   repository   pushable, not merely named
#   host         whether this machine can schedule BOSS at all
#
# Exit 0 when BOSS can work, 1 when it cannot. Advisory checks never fail the run.
#
# NAMED `checkup`, NOT `doctor`. The behaviour is the `consensus doctor` convention and the
# --probe flag is kept for exactly that reason, but "doctor" is now the name several other tools
# use for their own version of this, and a command that means something slightly different in
# every product is a command nobody trusts. This one word is ours. What --probe
# costs them. Without it, only free checks run; with it, a model is actually asked a question,
# which is the difference between "configured" and "working" and takes a few seconds and a few
# tokens to establish.
#
# --repair (BOSSAPP-895) maps every FAIL line to its known remedy. Without --apply it only SAYS
# what it would do (the dry run is the default); with --apply it runs the remedies that are safe
# and idempotent — start the services that are not running from the images already on this host
# (no build, no pull, so the prev-<tag> images `boss rollback` needs are never touched), restart
# an API that does not answer — then runs this checkup again and exits with ITS verdict. A
# remedy that is not safe to run unattended (a .env edit, a rebuild, the sandbox fence, a model
# or repository sign-in) is printed as the exact step for a person, never run.
set -uo pipefail

PROBE=0
REPAIR=0
APPLY=0
for arg in "$@"; do
  case "$arg" in
    --probe) PROBE=1 ;;
    --repair) REPAIR=1 ;;
    --apply) APPLY=1 ;;
    -h|--help)
      echo "usage: checkup.sh [--probe] [--repair [--apply]]"
      echo "  --probe   also ask a model a question (costs a few tokens; proves it works)"
      echo "  --repair  say the known remedy for each failed check (changes nothing)"
      echo "  --apply   with --repair: run the safe remedies, then check again"
      exit 0 ;;
  esac
done
if [ "$APPLY" -eq 1 ] && [ "$REPAIR" -eq 0 ]; then
  echo "checkup.sh: --apply goes with --repair" >&2
  exit 2
fi

ENV_FILE="${BOSS_ENV_FILE:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/.env}"
# .env is Docker data, not shell code. A model key or operator-added value may
# contain shell metacharacters; sourcing it would execute them on the host.
# Read the way Docker Compose reads it (its dotenv parser; checked against `docker compose
# config` case by case in apps/api/tests/test_improve_boss_recheck4.py): an `export ` prefix,
# spaces or tabs around `=`, the LAST definition wins; a quoted value ends at its closing quote
# (and may span lines; `\"` escapes one inside double quotes); an unquoted value ends at ` #`
# (a SPACE then `#` — a tab before `#` is part of the value) and loses trailing blanks. A quote
# that never closes makes Compose refuse the whole file, so then no value is read at all and
# env_file_error names the line.
_env_awk='
  function unq(v, q,   out, i, c) {
    if (q == "\047") return v
    out = ""
    for (i = 1; i <= length(v); i++) {
      c = substr(v, i, 1)
      if (c == "\\" && i < length(v)) {
        i++; c = substr(v, i, 1)
        if (c == "n") c = "\n"; else if (c == "t") c = "\t"; else if (c != "\"" && c != "\\") c = "\\" c
      }
      out = out c
    }
    return out
  }
  function close_at(v, q,   i, c) {
    for (i = 1; i <= length(v); i++) {
      c = substr(v, i, 1)
      if (q == "\"" && c == "\\") { i++; continue }
      if (c == q) return i
    }
    return 0
  }
  {
    sub(/\r$/, "")
    if (open) {
      buf = buf "\n" $0
      i = close_at($0, q)
      if (i) { open = 0; buf = substr(buf, 1, length(buf) - length($0) + i - 1); if (name == k) { v = unq(buf, q); found = 1 } }
      next
    }
    line = $0; sub(/^[ \t]+/, "", line)
    if (substr(line, 1, 1) == "#") next
    sub(/^export[ \t]+/, "", line)
    eq = index(line, "="); if (!eq) next
    name = substr(line, 1, eq - 1); sub(/[ \t]+$/, "", name)
    val = substr(line, eq + 1); sub(/^[ \t]+/, "", val)
    q = substr(val, 1, 1)
    if (q == "\"" || q == "\047") {
      rest = substr(val, 2); i = close_at(rest, q)
      if (!i) { open = 1; buf = rest; start = NR; next }
      val = unq(substr(rest, 1, i - 1), q)
    } else {
      i = index(val, " #"); if (i) val = substr(val, 1, i - 1)
      sub(/[ \t]+$/, "", val)
    }
    if (name == k) { v = val; found = 1 }
  }
  END {
    if (open) { if (mode == "error") print start; exit }
    if (mode == "value" && found) print v
  }'
env_value() {
  [ -f "$ENV_FILE" ] || return 0
  awk -v k="$1" -v mode=value "$_env_awk" "$ENV_FILE" 2>/dev/null || true
}
# The line of a quote that never closes (Compose then refuses the whole .env), or nothing.
env_file_error() {
  [ -f "$ENV_FILE" ] || return 0
  awk -v k="" -v mode=error "$_env_awk" "$ENV_FILE" 2>/dev/null || true
}
for key in BOSS_API_PORT BOSS_WEB_PORT BOSS_PREVIEW_PORT BOSS_DEFAULT_PROJECT_ID BOSS_HOST_API_KEY BOSS_API_KEY BOSS_PUBLIC_URL BOSS_API_BIND COMPOSE_PROJECT_NAME; do
  if [ -z "${!key:-}" ]; then
    value="$(env_value "$key")"
    [ -z "$value" ] || printf -v "$key" '%s' "$value"
  fi
done
export BOSS_ENV_FILE="$ENV_FILE"

# The compose project the containers belong to (install.sh exports COMPOSE_PROJECT_NAME; the
# default is boss-community). Every container name below is derived from it, never hardcoded,
# so a checkup of a second install on the same machine reads ITS containers.
STACK="${COMPOSE_PROJECT_NAME:-boss-community}"
API_PORT="${BOSS_API_PORT:-8000}"
WEB_PORT="${BOSS_WEB_PORT:-3000}"
# Previews open on their own port (docs/community/CONSOLE_AUTH.md): a tunnel without it shows the
# console but every preview link fails.
PREVIEW_PORT="${BOSS_PREVIEW_PORT:-3001}"
# The whole tunnel, in one command a person can paste on their laptop.
ssh_tunnel_hint() {
  printf 'ssh -L %s:127.0.0.1:%s -L %s:127.0.0.1:%s -L %s:127.0.0.1:%s user@this-server' \
    "$WEB_PORT" "$WEB_PORT" "$PREVIEW_PORT" "$PREVIEW_PORT" "$API_PORT" "$API_PORT"
}
PROJECT="${BOSS_DEFAULT_PROJECT_ID:-boss-dogfood}"
# 0.0.0.0 still answers on loopback. A specific --api-bind address does not.
API_BIND="${BOSS_API_BIND:-127.0.0.1}"
case "$API_BIND" in
  ""|127.0.0.1|0.0.0.0) API="http://127.0.0.1:${API_PORT}" ;;
  \[*) API="http://${API_BIND}:${API_PORT}" ;;
  *:*) API="http://[${API_BIND}]:${API_PORT}" ;;
  *) API="http://${API_BIND}:${API_PORT}" ;;
esac
# The host tools' own key (boss identity host-key); the shared key only until it is issued.
KEY="${BOSS_HOST_API_KEY:-${BOSS_API_KEY:-}}"
AUTH=(); [ -n "$KEY" ] && AUTH=(-H "Authorization: Bearer $KEY")

G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; B=$'\e[1m'; N=$'\e[0m'
fail=0
# Warnings are counted: "BOSS is ready" next to five warnings read as "nothing to do" (stranger
# test, rc10.27), so the verdict says how many there are.
warns=0
# Each FAIL may name its remedy (the second argument): what --repair offers for it.
FAILED=()
ok()   { printf "  ${G}ok${N}    %s\n" "$1"; }
warn() { printf "  ${Y}warn${N}  %s\n" "$1"; warns=$((warns + 1)); }
# A plain fact that needs nothing from anyone: not a warning, not counted.
note() { printf "  note  %s\n" "$1"; }
bad()  { printf "  ${R}FAIL${N}  %s\n" "$1"; fail=1; FAILED+=("${2:-}"); }

printf "\n${B}BOSS checkup${N}  (%s)\n\n" "$API"

# 0. .env itself: a quote that never closes makes Compose refuse the whole file.
_env_bad="$(env_file_error)"
[ -z "$_env_bad" ] || bad ".env line $_env_bad: a quote never closes — Compose refuses the file" env_quote

# 1. containers. FOUR are required; web and the bundled secret store are profiles, and a
# healthy install that runs neither is still a healthy install. The first version of this
# check hardcoded "expected 6" and failed a correct install — exactly the kind of wrong
# confident answer a checkup must not give.
DOCKER=(docker)
if ! docker info >/dev/null 2>&1; then
  if command -v sudo >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
    DOCKER=(sudo -n docker)
  else
    DOCKER=()
  fi
fi
compiled=""
if [ "${#DOCKER[@]}" -eq 0 ]; then
  bad "containers: Docker is unavailable (start Docker or run this checkup with sudo)" docker_down
else
  missing=""
  for svc in db api worker; do
    "${DOCKER[@]}" ps --filter "name=${STACK}-${svc}-" --format '{{.Names}}' 2>/dev/null \
      | grep -q . || missing="$missing $svc"
  done
  running=$("${DOCKER[@]}" ps --filter "name=${STACK}-" --format '{{.Names}}' 2>/dev/null | wc -l | tr -d ' ')
  if [ -z "$missing" ]; then
    ok "containers: $running running (db, api, worker required; web and secrets are optional)"
  else
    bad "containers: missing —$missing  (${BOSS_COMMAND:-boss} start)" containers_missing
  fi
fi

# 2. the API answers
if curl -fsS --max-time 10 "$API/health" >/dev/null 2>&1; then ok "api: /health answers on $API"
else bad "api: no answer on $API/health" api_silent; fi

# 3. the address compiled into the console — the one a browser must reach
#
# LABELLED AS WHAT IT IS, WHICH IS NOT THE CONSOLE'S OWN ADDRESS.
#
# This reads NEXT_PUBLIC_BOSS_API_URL: the API address baked into the web bundle. It was
# printed as `console: http://host:8000`, which reads as "the console is there" — so an
# operator opened :8000, got {"detail":"Not Found"} from the API, and reasonably concluded the
# install was broken. It was fine. That is the API port; the console is on WEB_PORT.
if [ "${#DOCKER[@]}" -gt 0 ]; then
  compiled=$("${DOCKER[@]}" exec "${STACK}-web-1" printenv NEXT_PUBLIC_BOSS_API_URL 2>/dev/null || echo "")
fi
if [ -z "$compiled" ]; then warn "console → API: could not read the address it was built with (web container not running?)"
elif printf '%s' "$compiled" | grep -q '127.0.0.1\|localhost'; then
  if [ -n "${BOSS_PUBLIC_URL:-}" ]; then
    bad "console → API: built with $compiled — a browser on another machine cannot reach that.
        Rebuild web with --public-url (see scripts/install/README.md)" console_loopback
  elif [ -n "${SSH_CONNECTION:-}" ]; then
    warn "console → API: $compiled uses loopback; from your laptop forward the console, previews and API over SSH: $(ssh_tunnel_hint)"
  else ok "console → API: $compiled (local install)"; fi
else ok "console → API: $compiled"; fi

# WHERE THE CONSOLE ACTUALLY IS, in the words of whoever is reading this.
#
# Every line below used to say http://127.0.0.1:3000. That is true on the box and false for the
# person reading it over SSH from a laptop, which is how this script is usually run. The host
# is taken from the address the console was built for, because that is already known to be one
# a browser can reach.
console_host=$(printf '%s' "$compiled" | sed -E 's#^[a-z]+://##; s#[:/].*$##')
if [ -n "${BOSS_CONSOLE_URL:-}" ]; then
  # boss doctor passes the install's bound origin (boss.sh console_base): where its sessions and
  # passkeys live, which beats any guess made here.
  CONSOLE_URL="${BOSS_CONSOLE_URL%/}"
elif [ -n "$console_host" ] && ! printf '%s' "$console_host" | grep -q '127.0.0.1\|localhost'; then
  CONSOLE_URL="http://${console_host}:${WEB_PORT}"
else
  # localhost, like the claim link: 127.0.0.1 is a different site for passkeys and sessions.
  CONSOLE_URL="http://localhost:${WEB_PORT}"
fi

# 4. models: connected AND with capacity
models=$(curl -fsS --max-time 15 "${AUTH[@]}" "$API/v1/settings?project_id=$PROJECT" 2>/dev/null)
engines=$(printf '%s' "$models" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(" ".join(d.get("connected_engines") or []))' 2>/dev/null || echo "")
if [ -n "$engines" ]; then ok "models connected: $engines"
else
  # NOT A FAILURE ON A FRESH INSTALL — it is the next step, and saying "FAIL" to someone who
  # has just installed correctly teaches them to distrust this output.
  warn "models: none connected yet — open Mission Control ($CONSOLE_URL) and connect one"
fi

advice=$(curl -fsS --max-time 10 "${AUTH[@]}" "$API/v1/projects/$PROJECT/host-advice" 2>/dev/null)
blocked=$(printf '%s' "$advice" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("headline") or "")' 2>/dev/null || echo "")

# 5. a model actually answers — configured is not working. Costs tokens, so --probe only.
if [ "$PROBE" -eq 1 ]; then
  reply=$(curl -fsS --max-time 120 -X POST "${AUTH[@]}" -H 'Content-Type: application/json' \
    "$API/v1/engine/agent/chat" \
    -d "{\"project_id\":\"$PROJECT\",\"actor\":\"executive_console\",\"message\":\"Reply with the single word OK.\"}" 2>/dev/null)
  if printf '%s' "$reply" | grep -qi "ok"; then ok "chat: a model answered"
  else bad "chat: no usable answer — a model is connected but not working" chat_silent; fi
else
  # Not a problem, a choice (asking costs tokens): a note, so it never counts as a warning.
  note "chat: not asked (run with --probe to prove a model actually answers)"
fi

# 6. repository, pushable
# Setup's own verdict (GET /v1/setup): the repository's last read/write/PR check.
setup=$(curl -fsS --max-time 15 "${AUTH[@]}" "$API/v1/setup?project_id=$PROJECT" 2>/dev/null)
repo_line=$(printf '%s' "$setup" | python3 -c '
import json, sys
try:
    repository = json.load(sys.stdin)["repository"]
    repos = repository.get("repos") or []
except (ValueError, KeyError, TypeError):
    print("unavailable")
    sys.exit()
if not repos:
    local = repository.get("local") or {}
    if local.get("full_name"):
        print("ok " + local["full_name"] + " — on this machine (" + str(local.get("project_name") or local.get("project_id")) + ")")
    else:
        print("none")
else:
    r = next((x for x in repos if x.get("default")), repos[0])
    p = r.get("pill") or {}
    print(("ok " if p.get("tone") in ("green", "amber", "busy") else "bad ") + str(r.get("full_name")) + " " + str(p.get("label") or ""))
' 2>/dev/null || echo unavailable)
case "$repo_line" in
  ok\ *) ok "repository: ${repo_line#ok }" ;;
  bad\ *) bad "repository: ${repo_line#bad } — fix it in Setup" repository ;;
  none) warn "repository: none configured for $PROJECT — open Setup › Repos to create or connect one" ;;
  *) warn "repository: could not read Setup for $PROJECT — check the API and host-key permissions" ;;
esac

# 7. can this machine run BOSS at all
if [ -n "$blocked" ]; then warn "host: $blocked"; else ok "host: scheduling BOSS normally"; fi

# NAMED ACCOUNTS (docs/community/IDENTITY_UPGRADE.md): the first visit to /claim creates the Owner
# account; the console password proves it is you, then works 30 days more as an Operator.
claim=""
if [ "${#DOCKER[@]}" -gt 0 ]; then
  claim=$("${DOCKER[@]}" exec -u boss "${STACK}-api-1" python -m boss_engine.identity.cli claim-status 2>/dev/null | tail -n 1 || echo "")
fi
# THE BUILD SANDBOX'S NETWORK FENCE (docs/community/SANDBOX.md). On a host without iptables owner
# match the api starts anyway and holds every build; say so here, with the fix.
if [ "${#DOCKER[@]}" -gt 0 ] &&
   "${DOCKER[@]}" exec "${STACK}-api-1" test -f /run/boss-shim/.network-unfenced 2>/dev/null; then
  bad "sandbox: this host cannot fence the build network, so builds are held — see docs/community/SANDBOX.md (or set BOSS_SANDBOX_NETWORK=off in .env and restart)" sandbox_fence
fi
# ENGINE INNER-SANDBOX SUPPORT (docs/community/ENGINE_SANDBOX.md), only when .env opts in: the
# containers must have been created with it, run under the AppArmor profile when asked for (the
# label proves the profile is loaded on the Docker host), and Codex's own sandbox must start in
# the API container, where builds start it (through boss-sandbox-exec, which only the api and
# runner containers carry: probed in the worker, the launcher was always "unavailable" — the
# enterprise lane, 2026-11-23). The failing layer is named, with its fix.
engine_mode="$(env_value BOSS_ENGINE_INNER_SANDBOX | tr -d "\"' " | tr '[:upper:]' '[:lower:]')"
case "$engine_mode" in
  ""|0|off|false|no|none) engine_mode="" ;;
  apparmor+seccomp) engine_mode="seccomp+apparmor" ;;
esac
if [ -n "$engine_mode" ] && [ "${#DOCKER[@]}" -gt 0 ]; then
  case "$engine_mode" in
    seccomp|seccomp+apparmor)
      _inner="$("${DOCKER[@]}" exec -u boss "${STACK}-api-1" python -m boss_engine.services.engine_inner_sandbox --expect "$engine_mode" 2>/dev/null | tail -n 1)"
      case "$_inner" in
        ok\ *) ok "engine sandbox: ${_inner#ok }" ;;
        bad\ *) bad "engine sandbox: ${_inner#bad }" engine_sandbox ;;
        *) bad "engine sandbox: the API container could not run the check (is it running? ${BOSS_COMMAND:-boss} logs api)" engine_sandbox ;;
      esac ;;
    *) bad "engine sandbox: BOSS_ENGINE_INNER_SANDBOX=$engine_mode in .env is not one of: seccomp, seccomp+apparmor" engine_sandbox ;;
  esac
fi
case "$claim" in
  unclaimed)
    # BOSSAPP-813: from the server's own network the console's https address is the claim itself.
    claim_origin="$(env_value BOSS_CONSOLE_PUBLIC_ORIGIN)"
    if [ -n "$claim_origin" ]; then
      warn "identity: unclaimed — nobody owns this BOSS yet. Open ${claim_origin%/} to claim this BOSS (from your own network); from elsewhere run: ${BOSS_COMMAND:-boss} identity setup-link"
    else
      warn "identity: unclaimed — nobody owns this BOSS yet. Run on this server: ${BOSS_COMMAND:-boss} identity setup-link (prints a one-hour link that makes you the Owner; open it in your browser)"
    fi ;;
  claimed*) ok "identity: $claim" ;;
  *) : ;;   # an older image without the identity CLI: nothing to say
esac

# 8. configuration drift — how far this install has wandered from a stock one.
#
# ADVISORY, NEVER A FAILURE. Most drift is correct: an install needs its own credentials, its
# own repo, its own caps. The point is that it be VISIBLE. Every "works there, not here" bug
# this install has had was a line in this list that nobody knew was there — a CI timeout of 20
# seconds, a reviewer turn cap, three coding agents on a box that fits one.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
drift_err=""
if drift=$(python3 "$HERE/drift.py" 2>"${TMPDIR:-/tmp}/boss-drift.$$"); then
  n=$(printf '%s' "$drift" | sed 's/\x1b\[[0-9;]*m//g' | grep -c '^  ~ ' || true)
  unread=$(printf '%s' "$drift" | sed 's/\x1b\[[0-9;]*m//g' | grep -c '^  ? ' || true)
  if [ "$n" -eq 0 ]; then ok "config: identical to a stock install"
  else ok "config: $n setting(s) differ from stock — scripts/install/drift.py to see which"; fi
  [ "$unread" -gt 0 ] && warn "config: $unread BOSS_ variable(s) set that nothing reads (drift.py names them)"
else
  drift_err="$(cat "${TMPDIR:-/tmp}/boss-drift.$$" 2>/dev/null || true)"
  # drift.py reads BOSS's own settings code, so it needs BOSS's Python packages. A host python3
  # without them (the usual case: BOSS runs in containers) is not a problem with the install;
  # say so plainly instead of an unexplained warning.
  if printf '%s' "$drift_err" | grep -q 'ModuleNotFoundError\|ImportError'; then
    note "config: drift report skipped (it needs BOSS's Python packages on this machine; nothing is wrong)"
  else
    warn "config: the drift report failed — run python3 scripts/install/drift.py to see why"
  fi
fi
rm -f "${TMPDIR:-/tmp}/boss-drift.$$"

# 9. what this install tells the BOSS project (docs/product/RUN_SCORECARDS.md). Said plainly
# every time. The words are the engine's ONE list (improve_boss.TELEMETRY_OFF_WORDS and
# DNT_ON_WORDS); test_the_off_words_are_one_list holds this case to it.
# Quotes are stripped: `BOSS_TELEMETRY="off"` in .env means off, as it does to the engine.
_unq() { tr -d "\"'" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'; }
_tel="$(env_value BOSS_TELEMETRY | _unq | tr '[:upper:]' '[:lower:]')"
_dnt="$(env_value DO_NOT_TRACK | _unq | tr '[:upper:]' '[:lower:]')"
_url="$(env_value BOSS_TELEMETRY_URL | _unq)"
_off=0
case "$_tel" in off|0|false|no|disabled|disable|none) _off=1 ;; esac
case "$_dnt" in 1|true|yes|on) _off=1 ;; esac
if [ "$_off" = 1 ]; then
  ok "sharing: off (BOSS_TELEMETRY=off or DO_NOT_TRACK=1) — nothing is sent"
elif [ -z "$_url" ]; then
  ok "sharing: no collector in .env — nothing is sent unless one is set in Govern › Sharing"
else
  ok "sharing: daily heartbeat to the collector in .env — opt out in Govern › Sharing or BOSS_TELEMETRY=off"
fi

# 10. THE ENTERPRISE NETWORK (docs/community/ENTERPRISE_NETWORK.md): every setting of the block
# is valid (the rule the installer applies before it saves .env), and the sandbox fence, asked
# INSIDE boss-egress (its DNS, its allowlist), lets each configured registry through. A registry
# the fence refuses fails every sandboxed install with a 403, so it is a FAIL, named by host.
_enterprise="$HERE/../../engine/boss_engine/services/enterprise_network.py"
if [ -f "$_enterprise" ] && [ -f "$ENV_FILE" ]; then
  while IFS= read -r _line; do
    case "$_line" in
      ok\ *) ok "${_line#ok }" ;;
      warn\ *) warn "${_line#warn }" ;;
      bad\ *) bad "${_line#bad }" enterprise_network ;;
    esac
  done < <(python3 "$_enterprise" summary "$ENV_FILE" 2>/dev/null)
  if [ "${#DOCKER[@]}" -gt 0 ] &&
     "${DOCKER[@]}" ps --format '{{.Names}}' 2>/dev/null | grep -qx "${STACK}-egress-1"; then
    while IFS= read -r _line; do
      case "$_line" in
        ok\ *) ok "fence: ${_line#ok }" ;;
        bad\ *) bad "fence: ${_line#bad }" enterprise_network ;;
      esac
    done < <("${DOCKER[@]}" exec "${STACK}-egress-1" python -m apps.egress.boss_egress.connect explain 2>/dev/null)
  fi
fi

# 11. THE DISK BUDGET (BOSSAPP-1459; docs/operations/DISK_BUDGET.md). Where this install's disk
# goes, by category, against the one budget (engine/boss_engine/services/disk_budget.py, run by
# path: it needs only the standard library). Advisory: a category at 80 % of its budget or past
# it is a warning that says what to do, never a failure.
_budget="$HERE/../../engine/boss_engine/services/disk_budget.py"
if [ -f "$_budget" ] && [ "${#DOCKER[@]}" -gt 0 ]; then
  _sudo=()
  [ "${DOCKER[0]}" = sudo ] && _sudo=(--sudo)
  while IFS= read -r _line; do
    case "$_line" in
      ok\ *) ok "${_line#ok }" ;;
      warn\ *) warn "${_line#warn }" ;;
      note\ *) note "${_line#note }" ;;
    esac
  done < <(python3 "$_budget" report --install-dir "$(dirname "$ENV_FILE")" ${_sudo[@]+"${_sudo[@]}"} 2>/dev/null)
fi

# 12. TLS (THREAT_MODEL R9; docs/community/tls.md). A listener published beyond loopback in plain
# HTTP is a warning, never a failure: the operator may run their own TLS proxy in front.
_tls="$HERE/tls_proxy.py"
if [ -f "$_tls" ]; then
  if _tls_mode="$(python3 "$_tls" check "$ENV_FILE" 2>&1 </dev/null)"; then
    [ "$_tls_mode" = off ] || ok "TLS: BOSS's proxy serves the console over HTTPS ($_tls_mode certificate)"
  else
    warn "$_tls_mode"
  fi
  while IFS= read -r _line; do
    [ -z "$_line" ] || warn "$_line"
  done < <(python3 "$_tls" warn-binds "$ENV_FILE" 2>/dev/null </dev/null)
fi

printf "\n"
if [ "$fail" -ne 0 ]; then printf "  ${R}${B}Not ready.${N} Fix the FAIL lines above, then run this again.\n\n"
elif [ "$warns" -eq 0 ]; then printf "  ${G}${B}BOSS is ready.${N}  Mission Control: %s\n\n" "$CONSOLE_URL"
else
  [ "$warns" -eq 1 ] && _w="1 warning" || _w="$warns warnings"
  printf "  ${G}${B}BOSS is running${N}, ${Y}%s to look at${N} (above).  Mission Control: %s\n\n" "$_w" "$CONSOLE_URL"
fi
# THE NEXT STEP, the same words the installer's card leads with: nobody owns a fresh BOSS until
# someone claims it, and Setup comes after that.
if [ "$fail" -eq 0 ] && [ "$claim" = unclaimed ] && [ -f "$HERE/next_step.sh" ]; then
  bash "$HERE/next_step.sh" --claim unclaimed --setup-url "${CONSOLE_URL}/?area=setup" \
    --boss "${BOSS_COMMAND:-boss}" --origin "$(env_value BOSS_CONSOLE_PUBLIC_ORIGIN)"
  printf "\n"
fi
[ "$REPAIR" -eq 1 ] && [ "$fail" -ne 0 ] || exit "$fail"

# ── --repair (BOSSAPP-895): every FAIL to its remedy ────────────────────────────────────────────
INSTALL_ROOT="$(dirname "$ENV_FILE")"
COMPOSE_FILE="$INSTALL_ROOT/scripts/install/community-compose.yml"
# Compose as `boss` runs it (boss.sh compose): the install's profiles, its project name and image
# tag. --no-build --pull never: only images already on this host, so nothing is rebuilt and the
# prev-<tag> images kept for `boss rollback` are left exactly as they are.
# The one compose-file resolver (compose_files.sh): the engine inner-sandbox overlay when .env
# opts in, so a repair never starts the containers without it.
BOSS_COMPOSE_FILES=(-f "$COMPOSE_FILE")
if [ -f "$INSTALL_ROOT/scripts/install/compose_files.sh" ]; then
  # shellcheck source=compose_files.sh
  . "$INSTALL_ROOT/scripts/install/compose_files.sh"
  boss_compose_files "$INSTALL_ROOT" "$ENV_FILE" || BOSS_COMPOSE_FILES=()
fi
repair_compose() {
  [ "${#BOSS_COMPOSE_FILES[@]}" -gt 0 ] || return 1
  # A repair that starts services (re)creates the worker: its memory cap goes into .env first
  # when absent (BOSSAPP-1540).
  if [ "${1:-}" = up ] && [ -f "$INSTALL_ROOT/scripts/install/worker_mem_limit.sh" ]; then
    BOSS_DOCKER_CMD="${DOCKER[*]}" bash "$INSTALL_ROOT/scripts/install/worker_mem_limit.sh" "$ENV_FILE" </dev/null || true
  fi
  if [ "${1:-}" = up ] && [ -f "$INSTALL_ROOT/scripts/install/host_mem_limits.sh" ]; then
    BOSS_DOCKER_CMD="${DOCKER[*]}" bash "$INSTALL_ROOT/scripts/install/host_mem_limits.sh" "$ENV_FILE" </dev/null || true
  fi
  local profiles=()
  [ "$(env_value BOSS_COMMUNITY_WEB_ENABLED)" = 0 ] || profiles+=(--profile web)
  [ "$(env_value BOSS_COMMUNITY_SECRET_STORE)" != infisical ] || profiles+=(--profile secrets)
  [ -z "$(env_value BOSS_EMAIL_DEV_INBOX)" ] || profiles+=(--profile mail)
  COMPOSE_PROJECT_NAME="$STACK" \
  BOSS_COMMUNITY_IMAGE_TAG="${BOSS_COMMUNITY_IMAGE_TAG:-$(env_value BOSS_COMMUNITY_IMAGE_TAG)}" \
    "${DOCKER[@]}" compose "${BOSS_COMPOSE_FILES[@]}" --env-file "$ENV_FILE" \
    ${profiles[@]+"${profiles[@]}"} "$@" </dev/null
}
wait_for_api() {
  local i
  for i in $(seq 1 "${BOSS_REPAIR_WAIT:-30}"); do
    curl -fsS --max-time 5 "$API/health" >/dev/null 2>&1 && return 0
    sleep 3
  done
  return 1
}
SAFE=()     # remedies run with --apply, in this order
MANUAL=()   # steps for a person
has() { local c; for c in ${FAILED[@]+"${FAILED[@]}"}; do [ "$c" = "$1" ] && return 0; done; return 1; }
if has containers_missing; then SAFE+=(start_services)
elif has api_silent && [ "${#DOCKER[@]}" -gt 0 ]; then SAFE+=(restart_api); fi
has docker_down && MANUAL+=("Docker: start it (Docker Desktop, or: sudo systemctl start docker), then run this again")
has env_quote && MANUAL+=(".env line $_env_bad: close the quote (or remove the line); Compose reads nothing until then")
has console_loopback && MANUAL+=("console address: rebuild web for its public address — scripts/install/README.md (public URL)")
has chat_silent && MANUAL+=("models: ${BOSS_COMMAND:-boss} connect (or Setup) to sign the model in again")
has repository && MANUAL+=("repository: Setup › Test access, then fix what it names")
has enterprise_network && MANUAL+=("enterprise network: fix the setting named above in .env, then ${BOSS_COMMAND:-boss} upgrade — docs/community/ENTERPRISE_NETWORK.md")
has engine_sandbox && MANUAL+=("engine sandbox: the Fix named above — docs/community/ENGINE_SANDBOX.md (a host profile is never loaded for you)")
has sandbox_fence && MANUAL+=("sandbox: docs/community/SANDBOX.md — turning the fence off is a security choice, never made for you")
describe() {
  case "$1" in
    start_services) echo "start the stopped services from the images on this host (compose up -d --no-build --pull never)" ;;
    restart_api) echo "restart the API container, then wait for /health" ;;
  esac
}

printf "${B}Repairs${N}\n"
if [ "${#SAFE[@]}" -eq 0 ] && [ "${#MANUAL[@]}" -eq 0 ]; then
  printf "  none known for the FAIL lines above\n\n"
  exit "$fail"
fi
for remedy in ${SAFE[@]+"${SAFE[@]}"}; do
  if [ "$APPLY" -eq 1 ]; then printf "  run   %s\n" "$(describe "$remedy")"
  else printf "  would %s\n" "$(describe "$remedy")"; fi
done
for step in ${MANUAL[@]+"${MANUAL[@]}"}; do printf "  you   %s\n" "$step"; done
if [ "$APPLY" -eq 0 ]; then
  [ "${#SAFE[@]}" -eq 0 ] || printf "\n  Nothing was changed. Run with --repair --apply to run the safe ones.\n"
  printf "\n"
  exit "$fail"
fi
applied=0
for remedy in ${SAFE[@]+"${SAFE[@]}"}; do
  case "$remedy" in
    start_services)
      if repair_compose up -d --no-build --pull never >/dev/null 2>&1; then applied=1
      else printf "  ${R}could not start the services${N}: boss logs, or Compose's own message above\n"; fi ;;
    restart_api)
      if repair_compose restart api >/dev/null 2>&1; then applied=1
      else printf "  ${R}could not restart the API${N}: ${BOSS_COMMAND:-boss} logs api\n"; fi ;;
  esac
done
if [ "$applied" -eq 1 ]; then
  wait_for_api || printf "  ${Y}the API is still not answering${N}; checking again anyway\n"
  printf "\n${B}Checking again${N}\n"
  again=(); [ "$PROBE" -eq 1 ] && again+=(--probe)
  exec bash "${BASH_SOURCE[0]}" ${again[@]+"${again[@]}"}
fi
printf "\n"
exit "$fail"
