#!/usr/bin/env bash
# Windows (Git Bash with Docker Desktop): the host shims. No-op elsewhere. scripts/install/windows/env.sh
case "$(uname -s 2>/dev/null)" in MINGW*|MSYS*|CYGWIN*|Windows)
  _bw_env="$(dirname "${BASH_SOURCE[0]:-$0}")/windows/env.sh"; [ ! -f "$_bw_env" ] || . "$_bw_env"; unset _bw_env ;; esac
# The run data keyring's OWN backup step (BOSSAPP-1522, docs/design/RUN_DATA_ENCRYPTION.md §10).
#
# The keyring (the master key a file-keyring install seals build files and trace payloads under)
# lives on its own volume, boss_community_run_data_keys, and backup.sh leaves it OUT of the
# database backup on purpose: a stolen backup must not hold the key with the data. So it needs
# this step of its own, and its file belongs somewhere else (another disk, a password manager's
# file vault, an offline copy). Without it, a restored database cannot open its sealed content.
#
#   backup-run-data-keys.sh --out DIR [--dir INSTALL_DIR]      write DIR/run-data-keys-<utc>.tar (0600)
#   backup-run-data-keys.sh --restore FILE [--dir INSTALL_DIR] put a keyring backup back
#
# Prints only the file written (or "restored"). Never prints a key. An install whose master key
# is in a KMS (BOSS_RUN_DATA_KMS other than file) has nothing here to back up: the KMS holds it.
set -euo pipefail
umask 077
INSTALL_DIR="${BOSS_INSTALL_DIR:-}"
OUT=""; RESTORE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="${2:?--dir needs a path}"; shift 2 ;;
    --out) OUT="${2:?--out needs a directory}"; shift 2 ;;
    --restore) RESTORE="${2:?--restore needs a file}"; shift 2 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ -n "$OUT" || -n "$RESTORE" ]] || { echo 'Say --out DIR or --restore FILE.' >&2; exit 2; }
[[ -z "$OUT" || -z "$RESTORE" ]] || { echo 'Use --out or --restore, not both.' >&2; exit 2; }
if [[ -z "$INSTALL_DIR" ]]; then
  INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fi
INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd -P)"
ENV_FILE="$INSTALL_DIR/.env"
COMPOSE_FILE="$INSTALL_DIR/scripts/install/community-compose.yml"
[[ -f "$ENV_FILE" && -f "$COMPOSE_FILE" ]] || { echo 'BOSS checkout and private .env are required.' >&2; exit 1; }
export BOSS_COMMUNITY_IMAGE_TAG="${BOSS_COMMUNITY_IMAGE_TAG:-${COMPOSE_PROJECT_NAME:-boss-community}}"
COMPOSE=(docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE")
KEYS=/var/lib/boss/run-data-keys

if [[ -n "$OUT" ]]; then
  mkdir -p "$OUT"
  OUT="$(cd "$OUT" && pwd -P)"
  case "$OUT/" in
    "$INSTALL_DIR/"*) echo 'The keyring backup must be outside the source checkout.' >&2; exit 1 ;;
  esac
  BACKUP_ROOT="${BOSS_BACKUP_DIR:-$HOME/boss-backups}"
  if [[ -d "$BACKUP_ROOT" ]] && [[ "$OUT/" == "$(cd "$BACKUP_ROOT" && pwd -P)/"* ]]; then
    echo "Refusing: $OUT is inside the database backups ($BACKUP_ROOT); keep the key apart from the data." >&2
    exit 1
  fi
  FILE="$OUT/run-data-keys-$(date -u +%Y%m%dT%H%M%SZ).tar"
  ( set -o noclobber; : > "$FILE" )
  chmod 600 "$FILE"
  "${COMPOSE[@]}" run --rm --no-deps --pull never -T --entrypoint tar api -C "$KEYS" -cf - . </dev/null > "$FILE"
  count="$(tar -tf "$FILE" | grep -c '\.key$' || true)"
  [[ "$count" -gt 0 ]] || { rm -f "$FILE"; echo 'The keyring is empty: nothing sealed yet, or the key is in a KMS.' >&2; exit 1; }
  printf '%s\n' "$FILE"
else
  [[ -f "$RESTORE" ]] || { echo "No such file: $RESTORE" >&2; exit 1; }
  tar -tf "$RESTORE" | grep -q '\.key$' || { echo 'That file holds no run data key.' >&2; exit 1; }
  if tar -tf "$RESTORE" | grep -vE '^(\./)?([0-9a-f]{16}\.key)?$' | grep -q .; then
    echo 'That file holds more than key files; refusing to unpack it.' >&2; exit 1
  fi
  "${COMPOSE[@]}" run --rm --no-deps --pull never -T --entrypoint sh api -c \
    "tar -xf - -C '$KEYS' --no-same-owner && chmod 700 '$KEYS' && chmod 600 '$KEYS'/*.key" < "$RESTORE"
  printf 'restored\n'
fi
