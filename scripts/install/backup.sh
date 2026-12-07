#!/usr/bin/env bash
# Windows (Git Bash with Docker Desktop): the host shims. No-op elsewhere. scripts/install/windows/env.sh
case "$(uname -s 2>/dev/null)" in MINGW*|MSYS*|CYGWIN*|Windows)
  _bw_env="$(dirname "${BASH_SOURCE[0]:-$0}")/windows/env.sh"; [ ! -f "$_bw_env" ] || . "$_bw_env"; unset _bw_env ;; esac
# Back up a running or safely stopped Community install before an upgrade or data purge.
set -euo pipefail
umask 077
trap 'exit 130' INT
trap 'exit 143' TERM

INSTALL_DIR="${BOSS_INSTALL_DIR:-}"
BACKUP_ROOT="${BOSS_BACKUP_DIR:-$HOME/boss-backups}"
LEAVE_STOPPED=0
RETENTION=1
RETENTION_DRY_RUN=0
AGE_RECIPIENTS=()
GPG_RECIPIENT="${BOSS_BACKUP_GPG_RECIPIENT:-}"
KEY_FILE="${BOSS_BACKUP_KEY_FILE:-}"
KEY_DIR="${BOSS_BACKUP_KEY_DIR:-}"
MASTER_KEY_OUT="${BOSS_BACKUP_MASTER_KEY_OUT:-}"
EXCLUDE_MASTER_KEY="${BOSS_BACKUP_EXCLUDE_MASTER_KEY:-0}"
MASTER_KEY_AGE_RECIPIENT="${BOSS_BACKUP_MASTER_KEY_AGE_RECIPIENT:-}"
MASTER_KEY_GPG_RECIPIENT="${BOSS_BACKUP_MASTER_KEY_GPG_RECIPIENT:-}"
MASTER_KEY_WRAP_KEY="${BOSS_BACKUP_MASTER_KEY_WRAP_KEY_FILE:-}"
NO_ENCRYPT=0
ALLOW_UNENCRYPTED="${BOSS_BACKUP_ALLOW_UNENCRYPTED:-0}"
S3_URI="${BOSS_BACKUP_S3_URI:-}"
S3_KMS_KEY_ID="${BOSS_BACKUP_S3_KMS_KEY_ID:-}"
S3_ENDPOINT_URL="${BOSS_BACKUP_S3_ENDPOINT_URL:-}"
SESSION_KEYS_FILE=""
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ARCHIVE_HELPER="$SCRIPT_DIR/backup_archive.py"
# WINDOWS: mkdir -m 700 means nothing to NTFS; give a directory this script just created an
# owner-only ACL that what it holds inherits (scripts/install/windows_acl.py). The key files
# themselves get theirs from backup_archive.py. A no-op on macOS and Linux.
win_private_dir() {
  case "$(uname -s 2>/dev/null)" in
    Windows) python3 "$SCRIPT_DIR/windows_acl.py" secure "$1" >/dev/null || {
      echo "Could not make $1 private (owner-only NTFS permissions); the reason is above." >&2; exit 1; } ;;
  esac
}

usage() {
  cat <<'EOF'
Usage: backup.sh [--dir INSTALL_DIR] [--backup-dir BACKUP_ROOT]
                 [--age-recipient RECIPIENT] [--gpg-recipient RECIPIENT]
                 [--key-file PATH] [--key-dir PATH]
                 [--master-key-out PATH | --exclude-master-key]
                 [--s3-uri s3://BUCKET/PREFIX] [--s3-kms-key-id KEY_ID]
                 [--s3-endpoint-url URL]
                 [--allow-unencrypted-local]
                 [--no-retention] [--retention-dry-run]

Creates an encrypted private backup of .env, BOSS and optional Infisical Postgres databases,
the BOSS artifacts and identity volumes, and the local repositories volume (the bare git
repositories of local projects, their only copy until published) with a completion manifest.
Backups are encrypted by default (age, GPG, or built-in authenticated AEAD with an operator key
kept outside the archive), and master.key is stripped from the data archive and written to a
separate wrapped key escrow file outside the backup directory (or excluded with
--exclude-master-key). Unencrypted local backups are refused unless --allow-unencrypted-local
or BOSS_BACKUP_ALLOW_UNENCRYPTED=1 is explicitly set.

CLI session secrets (Claude setup token and Codex auth JSON) in .env are left blank; their
decoded values are refused in decompressed database text and artifacts. Durable encrypted
connection records are retained. Writers pause during the snapshot and resume on success or
failure. If Postgres was stopped, it starts only for the snapshot and is stopped again before
this command returns. Prints only the backup directory path on stdout.

When --s3-uri (or BOSS_BACKUP_S3_URI) is set, encrypted backup artifacts (never keys) are
uploaded with mandatory server-side encryption (--sse aws:kms --sse-kms-key-id when
--s3-kms-key-id / BOSS_BACKUP_S3_KMS_KEY_ID is set, otherwise --sse AES256).

After a complete backup, older backups in BACKUP_ROOT are removed by the retention rule
(storage hygiene layer 1): keep the newest BOSS_BACKUP_KEEP (5) and the newest of each day of the
last BOSS_BACKUP_KEEP_DAYS (7), within BOSS_BACKUP_CAP_GB (10); oldest first; never the backup
just taken. Set them in .env or the environment. --retention-dry-run only says what would go;
--no-retention skips it. One line per removal, on stderr.
EOF
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="${2:?--dir needs a path}"; shift 2 ;;
    --leave-stopped) LEAVE_STOPPED=1; shift ;;
    --backup-dir) BACKUP_ROOT="${2:?--backup-dir needs a path}"; shift 2 ;;
    --age-recipient) AGE_RECIPIENTS+=("${2:?--age-recipient needs a recipient}"); shift 2 ;;
    --gpg-recipient) GPG_RECIPIENT="${2:?--gpg-recipient needs a recipient}"; shift 2 ;;
    --key-file) KEY_FILE="${2:?--key-file needs a path}"; shift 2 ;;
    --key-dir) KEY_DIR="${2:?--key-dir needs a path}"; shift 2 ;;
    --master-key-out) MASTER_KEY_OUT="${2:?--master-key-out needs a path}"; shift 2 ;;
    --exclude-master-key) EXCLUDE_MASTER_KEY=1; shift ;;
    --master-key-age-recipient) MASTER_KEY_AGE_RECIPIENT="${2:?--master-key-age-recipient needs a recipient}"; shift 2 ;;
    --master-key-gpg-recipient) MASTER_KEY_GPG_RECIPIENT="${2:?--master-key-gpg-recipient needs a recipient}"; shift 2 ;;
    --master-key-wrap-key) MASTER_KEY_WRAP_KEY="${2:?--master-key-wrap-key needs a path}"; shift 2 ;;
    --no-encrypt) NO_ENCRYPT=1; shift ;;
    --allow-unencrypted-local) ALLOW_UNENCRYPTED=1; shift ;;
    --s3-uri) S3_URI="${2:?--s3-uri needs an s3:// URI}"; shift 2 ;;
    --s3-kms-key-id) S3_KMS_KEY_ID="${2:?--s3-kms-key-id needs a key id}"; shift 2 ;;
    --s3-endpoint-url) S3_ENDPOINT_URL="${2:?--s3-endpoint-url needs a URL}"; shift 2 ;;
    --no-retention) RETENTION=0; shift ;;
    --retention-dry-run) RETENTION_DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
  esac
done
if [[ "$NO_ENCRYPT" -eq 1 && "$ALLOW_UNENCRYPTED" != "1" ]]; then
  echo 'Unencrypted backups are refused by default. Pass --allow-unencrypted-local or set BOSS_BACKUP_ALLOW_UNENCRYPTED=1 for legacy local-only compatibility.' >&2
  exit 2
fi
if [[ -z "$INSTALL_DIR" ]]; then
  [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]] || {
    echo 'A piped backup needs --dir PATH or BOSS_INSTALL_DIR.' >&2; exit 2;
  }
  INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fi

INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd -P)"
ENV_FILE="$INSTALL_DIR/.env"
COMPOSE_FILE="$INSTALL_DIR/scripts/install/community-compose.yml"
[[ -f "$ENV_FILE" && -f "$COMPOSE_FILE" ]] || {
  echo 'BOSS checkout and private .env are required before backup.' >&2; exit 1;
}
[[ -d "$INSTALL_DIR/.git" || -f "$INSTALL_DIR/.git" || -f "$INSTALL_DIR/.boss-shipped-commit" ]] || {
  echo 'A Git checkout or remote.sh source-commit marker is required.' >&2; exit 1;
}
mkdir -p "$BACKUP_ROOT"
BACKUP_ROOT="$(cd "$BACKUP_ROOT" && pwd -P)"
case "$BACKUP_ROOT/" in
  "$INSTALL_DIR/"*) echo 'Backups must be outside the source checkout.' >&2; exit 1 ;;
esac

# Prefer a Python interpreter that can run built-in AES-256-GCM (BOSS_PYTHON, install venv, or python3).
PYTHON="${BOSS_PYTHON:-}"
if [[ -z "$PYTHON" ]]; then
  if [[ -x "$INSTALL_DIR/.venv/bin/python" ]]; then
    PYTHON="$INSTALL_DIR/.venv/bin/python"
  else
    PYTHON="python3"
  fi
fi

# Read non-secret backup routing settings from .env only when not already set in the environment/flags.
# Never read BOSS_BACKUP_PASSPHRASE from .env: keys must never live beside the data they protect.
dotenv_str() {
  local value=""
  value="$(grep -m 1 "^$1=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
  value="${value#"${value%%[![:space:]]*}"}"; value="${value%"${value##*[![:space:]]}"}"
  value="${value#[\"\']}"; value="${value%[\"\']}"
  printf '%s' "$value"
}
if [[ ${#AGE_RECIPIENTS[@]} -eq 0 ]]; then
  _env_age="${BOSS_BACKUP_AGE_RECIPIENT:-$(dotenv_str BOSS_BACKUP_AGE_RECIPIENT)}"
  [[ -z "$_env_age" ]] || AGE_RECIPIENTS+=("$_env_age")
fi
[[ -n "$GPG_RECIPIENT" ]] || GPG_RECIPIENT="$(dotenv_str BOSS_BACKUP_GPG_RECIPIENT)"
[[ -n "$KEY_FILE" ]] || KEY_FILE="$(dotenv_str BOSS_BACKUP_KEY_FILE)"
[[ -n "$KEY_DIR" ]] || KEY_DIR="$(dotenv_str BOSS_BACKUP_KEY_DIR)"
[[ -n "$S3_URI" ]] || S3_URI="$(dotenv_str BOSS_BACKUP_S3_URI)"
[[ -n "$S3_KMS_KEY_ID" ]] || S3_KMS_KEY_ID="$(dotenv_str BOSS_BACKUP_S3_KMS_KEY_ID)"
[[ -n "$S3_ENDPOINT_URL" ]] || S3_ENDPOINT_URL="$(dotenv_str BOSS_BACKUP_S3_ENDPOINT_URL)"

# Build encryption arguments and fail closed before pausing writers or starting Postgres.
CREATE_ARGS=()
if [[ "$ALLOW_UNENCRYPTED" == "1" && ( "$NO_ENCRYPT" -eq 1 || ( ${#AGE_RECIPIENTS[@]} -eq 0 && -z "$GPG_RECIPIENT" && -z "$KEY_FILE" && -z "${BOSS_BACKUP_PASSPHRASE:-}" ) ) ]]; then
  if [[ -n "$S3_URI" ]]; then
    echo 'Refusing to upload an unencrypted backup archive to S3.' >&2
    exit 2
  fi
  CREATE_ARGS+=(--allow-unencrypted-local)
  [[ "$NO_ENCRYPT" -eq 0 ]] || CREATE_ARGS+=(--no-encrypt)
else
  if [[ ${#AGE_RECIPIENTS[@]} -gt 0 ]]; then
    command -v age >/dev/null 2>&1 || { echo 'age encryption was requested, but the age binary is not installed.' >&2; exit 1; }
    for _rcpt in "${AGE_RECIPIENTS[@]}"; do CREATE_ARGS+=(--age-recipient "$_rcpt"); done
  elif [[ -n "$GPG_RECIPIENT" ]]; then
    command -v gpg >/dev/null 2>&1 || { echo 'GPG encryption was requested, but the gpg binary is not installed.' >&2; exit 1; }
    CREATE_ARGS+=(--gpg-recipient "$GPG_RECIPIENT")
  elif [[ -n "$KEY_FILE" ]]; then
    [[ -f "$KEY_FILE" ]] || { echo "Backup operator keyfile not found: $KEY_FILE" >&2; exit 1; }
    CREATE_ARGS+=(--key-file "$KEY_FILE")
  elif [[ -n "${BOSS_BACKUP_PASSPHRASE:-}" ]]; then
    : # backup_archive.py reads BOSS_BACKUP_PASSPHRASE from environment
  else
    KEY_DIR="${KEY_DIR:-$HOME/.boss-backup-keys}"
    mkdir -p -m 700 "$KEY_DIR"
    KEY_DIR="$(cd "$KEY_DIR" && pwd -P)"
    case "$KEY_DIR/" in
      "$BACKUP_ROOT/"*) echo 'Backup key directory (--key-dir / BOSS_BACKUP_KEY_DIR) must be outside the backup directory.' >&2; exit 1 ;;
    esac
    CREATE_ARGS+=(--key-dir "$KEY_DIR")
  fi
  if [[ -n "$KEY_DIR" && ${#AGE_RECIPIENTS[@]} -gt 0 || -n "$KEY_DIR" && -n "$GPG_RECIPIENT" || -n "$KEY_DIR" && -n "$KEY_FILE" || -n "$KEY_DIR" && -n "${BOSS_BACKUP_PASSPHRASE:-}" ]]; then
    mkdir -p -m 700 "$KEY_DIR"
    KEY_DIR="$(cd "$KEY_DIR" && pwd -P)"
    case "$KEY_DIR/" in
      "$BACKUP_ROOT/"*) echo 'Backup key directory (--key-dir / BOSS_BACKUP_KEY_DIR) must be outside the backup directory.' >&2; exit 1 ;;
    esac
    CREATE_ARGS+=(--key-dir "$KEY_DIR")
  fi
  if [[ "$EXCLUDE_MASTER_KEY" == "1" ]]; then
    CREATE_ARGS+=(--exclude-master-key)
  elif [[ -n "$MASTER_KEY_OUT" ]]; then
    _mk_parent="$(dirname "$MASTER_KEY_OUT")"
    mkdir -p -m 700 "$_mk_parent"
    _mk_parent="$(cd "$_mk_parent" && pwd -P)"
    case "$_mk_parent/" in
      "$BACKUP_ROOT/"*) echo 'Master-key escrow path (--master-key-out) must be outside the backup directory.' >&2; exit 1 ;;
    esac
    CREATE_ARGS+=(--master-key-out "$_mk_parent/$(basename "$MASTER_KEY_OUT")")
  fi
  [[ -z "$MASTER_KEY_AGE_RECIPIENT" ]] || CREATE_ARGS+=(--master-key-age-recipient "$MASTER_KEY_AGE_RECIPIENT")
  [[ -z "$MASTER_KEY_GPG_RECIPIENT" ]] || CREATE_ARGS+=(--master-key-gpg-recipient "$MASTER_KEY_GPG_RECIPIENT")
  [[ -z "$MASTER_KEY_WRAP_KEY" ]] || CREATE_ARGS+=(--master-key-wrap-key "$MASTER_KEY_WRAP_KEY")
fi

DOCKER=(docker)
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
  boss_sudo_scope_safe "$ENV_FILE" || { echo "Cannot safely use sudo for this Docker selection. Use direct Docker access for custom projects, contexts or connection settings." >&2; exit 1; }
  if command -v sudo >/dev/null 2>&1 && sudo -n docker --host unix:///var/run/docker.sock info >/dev/null 2>&1; then
    DOCKER=(sudo -n docker --host unix:///var/run/docker.sock)
  else
    echo 'Docker daemon is unavailable to this user.' >&2; exit 1
  fi
fi
# The images are tagged with the compose project name (install.sh), not "local".
export BOSS_COMMUNITY_IMAGE_TAG="${BOSS_COMMUNITY_IMAGE_TAG:-${COMPOSE_PROJECT_NAME:-boss-community}}"
COMPOSE=("${DOCKER[@]}" compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" --profile web --profile secrets)
RUNNING="$("${COMPOSE[@]}" ps --status running --services)"
# The services that hold only test data (label kind=test, e.g. db-test): never paused or
# restarted for a backup or a rollback. db-test is named too, in case the config cannot be read.
test_services() {
  printf 'db-test\n'
  "${COMPOSE[@]}" --profile dev config --format json 2>/dev/null | python3 -c '
import json, sys
try:
    services = json.load(sys.stdin).get("services") or {}
except ValueError:
    services = {}
for name, svc in services.items():
    labels = svc.get("labels") or {}
    if isinstance(labels, list):
        labels = dict(item.split("=", 1) for item in labels if "=" in item)
    if labels.get("kind") == "test":
        print(name)
' 2>/dev/null || true
}
was_running() { [[ $'\n'"$RUNNING"$'\n' == *$'\n'"$1"$'\n'* ]]; }
EXISTING="$("${COMPOSE[@]}" ps --all --services)"
was_created() { [[ $'\n'"$EXISTING"$'\n' == *$'\n'"$1"$'\n'* ]]; }
if ! was_running db && ! was_created db; then
  echo 'The installed Postgres container is missing. See scripts/install/README.md, "Recover an older safe uninstall", before retrying; no database image was pulled or substituted.' >&2
  exit 1
fi
# Compose run may build a service that has both `build:` and `image:` when its
# tagged image is missing, even with `--pull never`. Refuse that before pausing
# writers or starting a stopped database.
LAYOUT="$("${COMPOSE[@]}" config --format json | python3 "$ARCHIVE_HELPER" layout)" || exit 1
API_IMAGE="$(printf '%s' "$LAYOUT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["api_image"])')"
if ! API_IMAGE_ID="$("${DOCKER[@]}" image inspect --format '{{.Id}}' "$API_IMAGE" 2>/dev/null)"; then
  echo "The installed API image $API_IMAGE is unavailable locally; backup will not build or pull it. Restore the reviewed local image before retrying." >&2
  exit 1
fi
API_CONTAINER="$("${COMPOSE[@]}" ps --all -q api)"
if [[ -n "$API_CONTAINER" ]]; then
  INSTALLED_API_IMAGE_ID="$("${DOCKER[@]}" inspect --format '{{.Image}}' "$API_CONTAINER")"
  # A previous upgrade can move the tag onto an image this container never started (the build
  # finished, compose up did not). The image the container is still running is the one
  # upgrade.sh kept as prev-$tag. That resume may back up. Any other divergence — a third
  # image, or a tag that was pulled — is still a substituted image.
  if [[ "$API_IMAGE_ID" != "$INSTALLED_API_IMAGE_ID" ]]; then
    _resumed=0
    if [[ -f "$INSTALL_DIR/.boss-rollback" ]]; then
      _recorded="$(grep -m 1 '^BOSS_IMAGE_TAG=' "$INSTALL_DIR/.boss-rollback" | cut -d= -f2- || true)"
      _prev="$(grep -m 1 '^BOSS_PREV_IMAGE_TAG=' "$INSTALL_DIR/.boss-rollback" | cut -d= -f2- || true)"
      if [[ "$_recorded" == "$BOSS_COMMUNITY_IMAGE_TAG" && -n "$_prev" ]]; then
        _prev_id="$("${DOCKER[@]}" image inspect --format '{{.Id}}' "boss-community-api:${_prev}" 2>/dev/null || true)"
        _digests="$("${DOCKER[@]}" image inspect --format '{{json .RepoDigests}}' "$API_IMAGE" 2>/dev/null || true)"
        if [[ -n "$_prev_id" && "$_prev_id" == "$INSTALLED_API_IMAGE_ID" ]]; then
          case "$_digests" in
            '[]'|null) _resumed=1 ;;
          esac
        fi
      fi
    fi
    [[ "$_resumed" == 1 ]] || {
      echo 'The API image tag differs from the installed container. Restore its reviewed local tag before backup; no image was pulled or substituted.' >&2
      exit 1
    }
  fi
fi
# Refuse missing volumes before Compose run could silently create an empty replacement.
for field in db_volume identity_volume artifacts_volume; do
  volume="$(printf '%s' "$LAYOUT" | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$field")"
  "${DOCKER[@]}" volume inspect "$volume" >/dev/null || { echo 'A recovery volume is missing; original data must be preserved.' >&2; exit 1; }
done
# LOCAL-FIRST PROJECTS (BOSSAPP-915): the repos volume holds local projects' bare repositories.
# An install from before local-first declares none; one that declares it but never started with
# it has no repositories yet. Either way there is nothing to lose, and the archive says so.
REPOS_VOLUME="$(printf '%s' "$LAYOUT" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("repos_volume") or "")')"
if [[ -n "$REPOS_VOLUME" ]] && ! "${DOCKER[@]}" volume inspect "$REPOS_VOLUME" >/dev/null 2>&1; then
  echo 'The local repositories volume has not been created yet; no local repositories to back up.' >&2
  REPOS_VOLUME=""
  LAYOUT="$(printf '%s' "$LAYOUT" | python3 -c 'import json,sys; d=json.load(sys.stdin); d.pop("repos_volume",None); print(json.dumps(d))')"
fi
DB_CONTAINER="$("${COMPOSE[@]}" ps --all -q db)"
DB_IMAGE_ID="$("${DOCKER[@]}" inspect --format '{{.Image}}' "$DB_CONTAINER")"
if was_running db; then
  "${COMPOSE[@]}" exec -T db pg_isready -U boss -d boss </dev/null >/dev/null || {
    echo 'BOSS Postgres is running but not ready; backup cannot continue.' >&2; exit 1;
  }
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP="$BACKUP_ROOT/boss-$STAMP-$$"
mkdir -m 700 "$BACKUP"
win_private_dir "$BACKUP"
trap 'rm -rf "$BACKUP"' EXIT
# Temporary inspection material stays inside the private incomplete archive.
SESSION_KEYS_FILE="$BACKUP/.excluded-sessions.json"
python3 "$ARCHIVE_HELPER" env "$ENV_FILE" "$BACKUP/.env" "$SESSION_KEYS_FILE"
printf '%s\n' "$LAYOUT" > "$BACKUP/.metadata.json"
# THE MANIFEST NAMES ITS INSTALL (BOSSAPP-1157): the Infra Agent's host helper deletes a backup
# only when manifest.json carries this install's id; without it a directory is never a candidate.
python3 - "$BACKUP/.metadata.json" "$API_IMAGE_ID" "$DB_IMAGE_ID" "$STAMP" \
  "$(grep -m 1 '^BOSS_INSTALL_ID=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)" <<'PYMETA'
import json, sys
from pathlib import Path
path = Path(sys.argv[1])
metadata = json.loads(path.read_text())
metadata.update(api_image_id=sys.argv[2], db_image_id=sys.argv[3], created_utc=sys.argv[4],
                install_id=(sys.argv[5] if len(sys.argv) > 5 else "") or None,
                owner="boss.backup", kind="backup.upgrade")
path.write_text(json.dumps(metadata))
PYMETA
if [[ -d "$INSTALL_DIR/.git" || -f "$INSTALL_DIR/.git" ]]; then
  git -C "$INSTALL_DIR" rev-parse HEAD > "$BACKUP/source-commit"
else
  # An archive-only install (remote.sh: `git archive` ships no .git). remote.sh now writes
  # the full 40-hex commit here, but an older install's marker — or one made before that fix
  # — can hold a SHORT sha, or even a TAG's own object hash instead of the commit it points
  # at (`git rev-parse --short <tag>` names an annotated tag, not its commit, without
  # `^{commit}`). Resolved when there happens to be a repo here to resolve it against;
  # otherwise this says plainly what is wrong and how to fix it, rather than copying an
  # ambiguous value into the backup's own record of what it holds.
  marker="$(cat "$INSTALL_DIR/.boss-shipped-commit" 2>/dev/null || true)"
  if [[ "$marker" =~ ^[0-9a-f]{40}$ ]]; then
    printf '%s\n' "$marker" > "$BACKUP/source-commit"
  elif resolved="$(git -C "$INSTALL_DIR" rev-parse --verify "${marker}^{commit}" 2>/dev/null)" \
       && [[ "$resolved" =~ ^[0-9a-f]{40}$ ]]; then
    printf '%s\n' "$resolved" > "$BACKUP/source-commit"
  else
    {
      echo "$INSTALL_DIR/.boss-shipped-commit holds '${marker:-nothing}', not a full commit"
      echo "sha, and there is no Git checkout here to resolve it against. Run"
      echo "remote.sh update (or ship) once more from a Git checkout of the source so a"
      echo "full 40-character commit is recorded, then back up again."
    } >&2
    exit 1
  fi
fi

# THE TEST POSTGRES IS NOT A BOSS WRITER (BOSSAPP-1335). db-test (compose profile `dev`, label
# kind=test) holds only test databases, never BOSS's data, and pausing it killed every agent's
# bench-DB test run mid-suite on each upgrade (five times on 2026-11-16). It — and any service
# labelled kind=test — keeps running through the backup.
TEST_SERVICES="$(test_services)"
PAUSED=()
while IFS= read -r service; do
  [[ -z "$service" || "$service" == db ]] && continue
  if [[ $'\n'"$TEST_SERVICES"$'\n' == *$'\n'"$service"$'\n'* ]]; then
    echo "Left the test Postgres ($service) running: it holds no BOSS data." >&2
    continue
  fi
  PAUSED+=("$service")
done <<< "$RUNNING"
DB_STARTED_FOR_BACKUP=0

restore_services() {
  local failed=0
  if [[ "$DB_STARTED_FOR_BACKUP" -eq 1 ]]; then
    "${COMPOSE[@]}" stop db </dev/null >&2 || failed=1
  fi
  if [[ ${#PAUSED[@]} -gt 0 ]]; then
    "${COMPOSE[@]}" start "${PAUSED[@]}" </dev/null >&2 || failed=1
  fi
  return "$failed"
}

on_exit() {
  local status=$?
  trap - EXIT
  rm -f "$SESSION_KEYS_FILE" "$BACKUP/.metadata.json" "$BACKUP/.identity-state.json" "$BACKUP/.run-data-keys.json"
  # An interrupted or failed snapshot never has a completion claim.
  if [[ "$status" -ne 0 ]]; then rm -f "$BACKUP/manifest.json"; fi
  if ! restore_services; then
    echo 'Backup could not restore the previous service state; inspect docker compose ps.' >&2
    status=1
  fi
  if [[ "$status" -ne 0 ]]; then
    rm -rf "$BACKUP"
    echo "Backup incomplete and discarded; upgrade/purge must not continue." >&2
  fi
  exit "$status"
}
trap on_exit EXIT

if [[ ${#PAUSED[@]} -gt 0 ]]; then
  echo 'Pausing BOSS writers for a consistent backup...' >&2
  "${COMPOSE[@]}" stop "${PAUSED[@]}" </dev/null >&2
fi
if ! was_running db; then
  echo 'Starting the existing BOSS database temporarily for a recovery backup...' >&2
  DB_STARTED_FOR_BACKUP=1
  # Compose start uses the stopped container's original image ID. `up` can
  # recreate it from a mutable image tag even when pulling is disabled.
  "${COMPOSE[@]}" start db </dev/null >&2
  ready=0
  for attempt in {1..60}; do
    if "${COMPOSE[@]}" exec -T db pg_isready -U boss -d boss </dev/null >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 2
  done
  [[ "$ready" -eq 1 ]] || { echo 'BOSS Postgres did not become ready; backup cannot continue.' >&2; exit 1; }
fi
"${COMPOSE[@]}" exec -T db pg_dump -U boss -d boss -Fc </dev/null > "$BACKUP/boss.dump"
INFISICAL_EXISTS="$("${COMPOSE[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U boss -d boss -Atc "SELECT 1 FROM pg_database WHERE datname='infisical'" </dev/null)"
if [[ "$INFISICAL_EXISTS" == 1 ]]; then
  "${COMPOSE[@]}" exec -T db pg_dump -U boss -d infisical -Fc </dev/null > "$BACKUP/infisical.dump"
fi
# Read the snapshot's non-secret key check value while all application writers are stopped.
IDENTITY_TABLES="$("${COMPOSE[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U boss -d boss -Atc "SELECT to_regclass('public.identity_vault_keks') IS NOT NULL" </dev/null)"
[[ "$IDENTITY_TABLES" == t || "$IDENTITY_TABLES" == f ]] || { echo 'Could not determine database identity state.' >&2; exit 1; }
if [[ "$IDENTITY_TABLES" == t ]]; then
  "${COMPOSE[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U boss -d boss -Atc \
    "SELECT json_build_object('kcvs', (SELECT coalesce(json_agg(encode(kcv,'hex')), '[]') FROM identity_vault_keks WHERE retired_at IS NULL), 'items', (SELECT count(*) FROM identity_vault_items WHERE status <> 'revoked'))" </dev/null > "$BACKUP/.identity-state.json"
else
  printf '{"kcvs":[],"items":0}\n' > "$BACKUP/.identity-state.json"
fi
# RUN DATA KEYS (BOSSAPP-1522): which master keys sealed this database's run data — ids and
# providers, never material — so a restore can say what it needs. The file keyring itself is NOT
# archived here: it is on its own volume, kept apart from the data (backup-run-data-keys.sh).
RUN_DATA_TABLES="$("${COMPOSE[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U boss -d boss -Atc "SELECT to_regclass('public.run_data_master_keys') IS NOT NULL" </dev/null)"
if [[ "$RUN_DATA_TABLES" == t ]]; then
  "${COMPOSE[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U boss -d boss -Atc \
    "SELECT coalesce(json_agg(json_build_object('id', master_key_id, 'provider', provider, 'status', status) ORDER BY created_at), '[]') FROM run_data_master_keys WHERE status <> 'retired'" </dev/null > "$BACKUP/.run-data-keys.json"
else
  printf '[]\n' > "$BACKUP/.run-data-keys.json"
fi
# The repos volume is archived inside the same pause of writers as the database dump, so a local
# project's commits and its change-set rows describe the same moment.
ARCHIVE_KINDS=(artifacts identity)
[[ -z "$REPOS_VOLUME" ]] || ARCHIVE_KINDS+=(repos)
for kind in "${ARCHIVE_KINDS[@]}"; do
  "${COMPOSE[@]}" run --rm --no-deps --pull never -T --entrypoint tar api \
    -C "/var/lib/boss/$kind" -cf - . </dev/null > "$BACKUP/$kind.tar"
done
# Parse the entire decompressed custom-format dumps. Never patch binary bytes.
for dump in "$BACKUP/boss.dump" "$BACKUP/infisical.dump"; do
  [[ -f "$dump" ]] || continue
  "${COMPOSE[@]}" exec -T db pg_restore --file=- < "$dump" | python3 "$ARCHIVE_HELPER" scan "$SESSION_KEYS_FILE"
done
python3 - "$BACKUP/.metadata.json" "$BACKUP/.identity-state.json" "$BACKUP/.run-data-keys.json" <<'PYMETA'
import json, sys
from pathlib import Path
path = Path(sys.argv[1])
metadata = json.loads(path.read_text())
metadata['identity_state'] = json.loads(Path(sys.argv[2]).read_text())
metadata['identity_state']['run_data_master_keys'] = json.loads(Path(sys.argv[3]).read_text() or '[]')
path.write_text(json.dumps(metadata))
PYMETA
"$PYTHON" "$ARCHIVE_HELPER" create "$BACKUP" "$BACKUP/.metadata.json" "$SESSION_KEYS_FILE" ${CREATE_ARGS[@]+"${CREATE_ARGS[@]}"}
if grep -q '"provider" *: *"file"' "$BACKUP/.run-data-keys.json" 2>/dev/null; then
  echo 'Run data is sealed under the file keyring, which this backup leaves out on purpose. Back it up apart: scripts/install/backup-run-data-keys.sh --out <a place that is not this backup directory>.' >&2
fi
rm -f "$SESSION_KEYS_FILE" "$BACKUP/.metadata.json" "$BACKUP/.identity-state.json" "$BACKUP/.run-data-keys.json"
SESSION_KEYS_FILE=""
if [[ -n "$S3_URI" ]]; then
  s3_args=("$BACKUP" "$S3_URI")
  [[ -z "$S3_KMS_KEY_ID" ]] || s3_args+=(--kms-key-id "$S3_KMS_KEY_ID")
  [[ -z "$S3_ENDPOINT_URL" ]] || s3_args+=(--endpoint-url "$S3_ENDPOINT_URL")
  "$PYTHON" "$ARCHIVE_HELPER" upload "${s3_args[@]}" </dev/null >&2
fi
# RETENTION (storage hygiene layer 1, BOSSAPP-1146): this backup is complete, so older ones may
# go. A setting comes from the environment, else from the install's .env, else the default.
# Best effort: a retention problem is reported, never a reason to call the backup failed.
# A quoted or padded value ("10", ' 7 ') is the number inside; anything that is not a number
# is the default, said once, rather than a silently skipped rule.
env_or_dotenv() {
  local value="${!1:-}"
  [[ -n "$value" ]] || value="$(grep -m 1 "^$1=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
  value="${value#"${value%%[![:space:]]*}"}"; value="${value%"${value##*[![:space:]]}"}"
  value="${value#[\"\']}"; value="${value%[\"\']}"
  if [[ -n "$value" && ! "$value" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    echo "backup retention: $1='$value' is not a number; using the default $2." >&2
    value=""
  fi
  printf '%s\n' "${value:-$2}"
}
if [[ "$RETENTION" -eq 1 ]]; then
  retention_args=(--keep "$(env_or_dotenv BOSS_BACKUP_KEEP 5)"
                  --keep-days "$(env_or_dotenv BOSS_BACKUP_KEEP_DAYS 7)"
                  --cap-gb "$(env_or_dotenv BOSS_BACKUP_CAP_GB 10)"
                  --protect "$BACKUP")
  [[ "$RETENTION_DRY_RUN" -eq 0 ]] || retention_args+=(--dry-run)
  python3 "$ARCHIVE_HELPER" retention "$BACKUP_ROOT" "${retention_args[@]}" </dev/null >&2 ||
    echo 'backup retention: could not apply the retention rule; the new backup is complete and nothing was removed by it.' >&2
fi
if [[ "$LEAVE_STOPPED" -eq 1 ]]; then
  if [[ "$DB_STARTED_FOR_BACKUP" -eq 1 ]]; then "${COMPOSE[@]}" stop db </dev/null >&2; fi
else
  restore_services
fi
PAUSED=()
DB_STARTED_FOR_BACKUP=0
trap - EXIT
printf '%s\n' "$BACKUP"
