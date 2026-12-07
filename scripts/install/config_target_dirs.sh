#!/usr/bin/env bash
# CONFIG TARGET FOLDERS ON THE INSTALL MACHINE (docs/community/DEPLOY_CONFIG.md, BOSSAPP-1593).
#
# A "This machine" config target is a folder BOSS writes a system's configuration into (a gateway's
# partner files). On an install BOSS runs in a container, and the base compose file mounts no
# host folder for it: such a target wrote into the container, where the gateway never reads.
#
# OPT-IN, FROM .env ONLY (never the shell's environment):
#
#   BOSS_CONFIG_TARGET_DIRS=/srv/gateway[,/srv/other]
#
# Each listed host folder is mounted READ-WRITE into api and worker at the FIXED path
# /var/lib/boss/config-targets/<folder name> (so /srv/gateway is
# /var/lib/boss/config-targets/gateway inside BOSS), and that path becomes a config deploy root
# (BOSS_CONFIG_TARGET_MOUNTS, read by services/config_deploy.deploy_roots). Unset (the default),
# nothing is mounted and this file writes no overlay.
#
# ONLY WHERE BUILDS CANNOT REACH IT: the overlay is written only when build sandboxes run as their
# own uids (BOSS_SANDBOX_ISOLATION=required, the default). The mount parent
# /var/lib/boss/config-targets is boss:boss 0700 in the image, so no sandbox uid can enter it; with
# isolation `auto` or `off` a build may run as BOSS's own uid, and the folders are not mounted.
#
# A folder is refused unless EVERY rule holds (its resolved path, symlinks followed, is what is
# checked and mounted):
#   - an absolute path to an existing folder, letters, digits and . _ + - / only, no hidden part,
#     at least two levels deep;
#   - not a system tree (/etc, /usr, /var/lib, /var/log, /var/spool, /run, /opt/homebrew,
#     /System, /Library, ...), not a home folder's top (/home/<x>, /Users/<x>, /root), not
#     /Users/Shared, not your home (or the invoking user's, under sudo) or a folder above it,
#     and not <home>/Library, <home>/bin or <home>/Applications;
#   - not BOSS's install folder, a folder inside it, or a folder above it;
#   - owned by root, the install's owner or BOSS's uid (100); not writable by everyone; holding
#     no executable file and no home dotfile (.bashrc, .ssh, ...);
#   - every folder above it owned by root or the install's owner and writable by nobody else
#     (a root-owned sticky folder such as /tmp aside): Docker resolves the bind source again on
#     every restart, so nobody else may swap a folder on the way.
# At most 8 folders, with distinct names.
#
# Sourced: boss_config_target_overlay INSTALL_ABS ENV_FILE writes
#   <install>/.boss/config-targets.compose.yml and prints its path (prints nothing when unset;
#   a stale overlay is removed). Returns 1 with the reason on stderr when a folder is refused.
# Run:     config_target_dirs.sh INSTALL_DIR [ENV_FILE] checks and prints the folders as
#   "<host path> -> <path inside BOSS>".

BOSS_CONFIG_TARGET_MOUNT_ROOT=/var/lib/boss/config-targets
BOSS_CONFIG_TARGET_MAX=8

# Refused with everything beneath them.
_BOSS_CT_SYSTEM_TREES=(/bin /boot /dev /etc /lib /lib32 /lib64 /libx32 /proc /root /run /sbin /sys
  /usr /var/lib /var/log /var/spool /var/cache /var/mail /var/run /var/tmp /snap /opt/homebrew
  /System /Library /Applications /cores /Users/Shared /private/etc /private/var/run
  /private/var/db /private/var/root /private/var/log /private/var/spool /private/var/lib)
# Refused as themselves (a folder beneath them is fine).
_BOSS_CT_TOO_WIDE=(/ /var /home /Users /opt /srv /mnt /media /tmp /private /private/var
  /private/tmp /Volumes /data)
# A home's own tools: refused with everything beneath them, in every home checked.
_BOSS_CT_HOME_TREES=(Library bin Applications)
# A home's dotfiles: a folder holding one of these is a home, not a gateway's folder.
_BOSS_CT_HOME_DOTFILES=(.bashrc .bash_profile .profile .zshrc .zprofile .ssh .gnupg .aws .config
  .local .kube .docker .netrc .git-credentials)

boss_config_target_raw() {
  local env_file="$1" raw
  raw="$(grep -E '^[[:space:]]*BOSS_CONFIG_TARGET_DIRS=' "$env_file" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  # Quotes and a trailing comment go; spaces only around the commas (a space inside a path is
  # kept, and refused by boss_config_target_problem).
  printf '%s' "$raw" | tr -d "\"'\r" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/[[:space:]]*,[[:space:]]*/,/g'
}

# The build sandbox's isolation from .env (unset: required, config.py's default).
boss_config_target_isolation() {
  local raw
  raw="$(grep -E '^[[:space:]]*BOSS_SANDBOX_ISOLATION=' "$1" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  raw="$(printf '%s' "$raw" | tr -d "\"' \t\r" | tr '[:upper:]' '[:lower:]')"
  printf '%s' "${raw:-required}"
}

_boss_ct_under() {  # PATH is ROOT or beneath it
  [[ "$1" == "$2" || "$1" == "${2%/}/"* ]]
}

# "<uid> <mode string>" of a path, with no stat flavour (ls -ldn is the same on macOS and Linux).
_boss_ct_stat() {
  local line
  line="$(ls -ldn "$1" 2>/dev/null)" || return 1
  # shellcheck disable=SC2086
  set -- $line
  printf '%s %s\n' "$3" "$1"
}

# The invoking user's home under sudo (HOME is root's there), else nothing.
_boss_ct_sudo_home() {
  local u="${SUDO_USER:-}" h=""
  [[ "$u" =~ ^[a-z_][a-z0-9_.-]*$ ]] || return 0
  if command -v getent >/dev/null 2>&1; then
    h="$(getent passwd "$u" | cut -d: -f6)"
  elif command -v dscl >/dev/null 2>&1; then
    h="$(dscl . -read "/Users/$u" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
  fi
  printf '%s' "$h"
}

_boss_ct_refuse() { echo "BOSS_CONFIG_TARGET_DIRS: $*" >&2; return 1; }

# One folder: prints its resolved path, or the reason on stderr and returns 1.
boss_config_target_problem() {
  local raw="$1" install_abs="$2" real t part depth=0 home home_real owner mode up install_uid
  [[ "$raw" == /* ]] || { _boss_ct_refuse "'$raw' is not an absolute path."; return 1; }
  [[ "$raw" =~ ^[A-Za-z0-9._+/-]+$ ]] || {
    _boss_ct_refuse "'$raw' has characters other than letters, digits and . _ + - /."; return 1; }
  [[ -d "$raw" ]] || { _boss_ct_refuse "'$raw' is not an existing folder on this machine. Create it first."; return 1; }
  real="$(cd "$raw" 2>/dev/null && pwd -P)" || { _boss_ct_refuse "'$raw' cannot be opened."; return 1; }
  [[ "$real" =~ ^[A-Za-z0-9._+/-]+$ ]] || {
    _boss_ct_refuse "'$raw' resolves to a path with other characters ($real)."; return 1; }
  IFS=/ read -r -a _parts <<< "${real#/}"
  for part in ${_parts[@]+"${_parts[@]}"}; do
    [[ -n "$part" ]] || continue
    [[ "$part" != .* ]] || { _boss_ct_refuse "'$raw' is inside a hidden folder ($real)."; return 1; }
    depth=$((depth + 1))
  done
  for t in "${_BOSS_CT_TOO_WIDE[@]}"; do
    [[ "$real" != "$t" ]] || { _boss_ct_refuse "'$raw' ($real) is too wide; give the gateway's own folder, such as /srv/gateway."; return 1; }
  done
  [[ $depth -ge 2 ]] || { _boss_ct_refuse "'$raw' ($real) is too wide; give a folder at least two levels deep, such as /srv/gateway."; return 1; }
  for t in "${_BOSS_CT_SYSTEM_TREES[@]}"; do
    ! _boss_ct_under "$real" "$t" || { _boss_ct_refuse "'$raw' ($real) is in the system tree $t, which BOSS never mounts."; return 1; }
  done
  [[ ! "$real" =~ ^/(home|Users|private/home)/[^/]+$ ]] || {
    _boss_ct_refuse "'$raw' ($real) is a home folder; give the gateway's own folder."; return 1; }
  for home in "${HOME:-}" "$(_boss_ct_sudo_home)"; do
    [[ -n "$home" ]] || continue
    home_real="$(cd "$home" 2>/dev/null && pwd -P || printf '%s' "$home")"
    ! _boss_ct_under "$home_real" "$real" || { _boss_ct_refuse "'$raw' ($real) is your home folder or a folder above it; give the gateway's own folder."; return 1; }
    for t in "${_BOSS_CT_HOME_TREES[@]}"; do
      ! _boss_ct_under "$real" "$home_real/$t" || { _boss_ct_refuse "'$raw' ($real) is in $home_real/$t, a home's own programs and settings."; return 1; }
    done
  done
  if [[ -n "$install_abs" ]]; then
    ! _boss_ct_under "$real" "$install_abs" || { _boss_ct_refuse "'$raw' ($real) is inside BOSS's install folder, which is never mounted."; return 1; }
    ! _boss_ct_under "$install_abs" "$real" || { _boss_ct_refuse "'$raw' ($real) holds BOSS's install folder, which is never mounted."; return 1; }
    install_uid="$(_boss_ct_stat "$install_abs" | cut -d' ' -f1)"
  fi
  install_uid="${install_uid:-$(id -u)}"
  # THE FOLDER ITSELF: whose it is, who may write it, what is in it.
  read -r owner mode <<< "$(_boss_ct_stat "$real")"
  [[ "$owner" == 0 || "$owner" == "$install_uid" || "$owner" == 100 ]] || {
    _boss_ct_refuse "'$raw' ($real) belongs to uid $owner; it must belong to root, the install's owner (uid $install_uid) or BOSS (uid 100)."; return 1; }
  [[ "${mode:8:1}" != w ]] || { _boss_ct_refuse "'$raw' ($real) is writable by everyone; remove that (chmod o-w)."; return 1; }
  for t in "${_BOSS_CT_HOME_DOTFILES[@]}"; do
    [[ ! -e "$real/$t" ]] || { _boss_ct_refuse "'$raw' ($real) holds $t: it looks like a home folder, not a gateway's folder."; return 1; }
  done
  if [[ -n "$(find "$real" -xdev -maxdepth 6 -type f \( -perm -0100 -o -perm -0010 -o -perm -0001 \) -print 2>/dev/null | head -n 1)" ]]; then
    _boss_ct_refuse "'$raw' ($real) holds an executable file; give a folder of configuration only."; return 1
  fi
  # EVERY FOLDER ABOVE IT: nobody else may swap it (Docker resolves the bind source on restart).
  up="${real%/*}"
  while [[ -n "$up" ]]; do
    read -r owner mode <<< "$(_boss_ct_stat "$up")"
    if [[ "${mode:9:1}" == t || "${mode:9:1}" == T ]] && [[ "$owner" == 0 ]]; then
      :   # a root-owned sticky folder (/tmp): nobody can rename what is not theirs
    else
      [[ "$owner" == 0 || "$owner" == "$install_uid" ]] || {
        _boss_ct_refuse "'$raw' ($real): the folder above it, $up, belongs to uid $owner; every folder above it must belong to root or the install's owner."; return 1; }
      [[ "${mode:5:1}" != w && "${mode:8:1}" != w ]] || {
        _boss_ct_refuse "'$raw' ($real): the folder above it, $up, is writable by others; every folder above it must be writable only by its owner."; return 1; }
    fi
    up="${up%/*}"
  done
  printf '%s\n' "$real"
}

# Every folder: prints "<resolved host path>|<name>" lines; returns 1 on the first refusal.
boss_config_target_dirs() {
  local env_file="$1" install_abs="$2" raw item real name n=0 seen=","
  raw="$(boss_config_target_raw "$env_file")"
  [[ -n "$raw" ]] || return 0
  IFS=, read -r -a _items <<< "$raw"
  for item in ${_items[@]+"${_items[@]}"}; do
    [[ -n "$item" ]] || continue
    n=$((n + 1))
    [[ $n -le $BOSS_CONFIG_TARGET_MAX ]] || { echo "BOSS_CONFIG_TARGET_DIRS: at most $BOSS_CONFIG_TARGET_MAX folders." >&2; return 1; }
    real="$(boss_config_target_problem "$item" "$install_abs")" || return 1
    name="${real##*/}"
    [[ "$seen" != *",$name,"* ]] || { echo "BOSS_CONFIG_TARGET_DIRS: two folders are named '$name'; each is mounted by its name, so give folders with different names." >&2; return 1; }
    seen="$seen$name,"
    printf '%s|%s\n' "$real" "$name"
  done
}

boss_config_target_overlay() {
  local install_abs="$1" env_file="$2" lines out tmp line host name mounts="" isolation
  out="$install_abs/.boss/config-targets.compose.yml"
  lines="$(boss_config_target_dirs "$env_file" "$install_abs")" || return 1
  if [[ -n "$lines" ]]; then
    isolation="$(boss_config_target_isolation "$env_file")"
    [[ "$isolation" == required ]] || {
      _boss_ct_refuse "the folders are mounted only while build sandboxes run as their own users (BOSS_SANDBOX_ISOLATION=required, the default); it is '$isolation', so a build could reach them. docs/community/DEPLOY_CONFIG.md"
      return 1; }
  fi
  if [[ -z "$lines" ]]; then
    rm -f "$out"
    return 0
  fi
  mkdir -p "$install_abs/.boss" || return 1
  tmp="$install_abs/.boss/.config-targets.compose.yml.$$"
  {
    echo "# Generated from BOSS_CONFIG_TARGET_DIRS in .env by scripts/install/config_target_dirs.sh."
    echo "# Rewritten on every lifecycle command; edit .env, not this file. docs/community/DEPLOY_CONFIG.md"
    echo "x-boss-config-targets: &boss-config-targets"
    echo "  volumes:"
    while IFS='|' read -r host name; do
      [[ -n "$host" ]] || continue
      echo "    - type: bind"
      echo "      source: \"$host\""
      echo "      target: $BOSS_CONFIG_TARGET_MOUNT_ROOT/$name"
      echo "      bind:"
      echo "        create_host_path: false"
      mounts="${mounts:+$mounts,}$BOSS_CONFIG_TARGET_MOUNT_ROOT/$name"
    done <<< "$lines"
    echo "  environment:"
    echo "    BOSS_CONFIG_TARGET_MOUNTS: \"$mounts\""
    echo "services:"
    echo "  api: *boss-config-targets"
    echo "  worker: *boss-config-targets"
  } > "$tmp" && mv -f "$tmp" "$out" || { rm -f "$tmp"; return 1; }
  printf '%s\n' "$out"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  [[ $# -ge 1 ]] || { echo "usage: config_target_dirs.sh INSTALL_DIR [ENV_FILE]" >&2; exit 2; }
  _abs="$(cd "$1" && pwd -P)"
  _lines="$(boss_config_target_dirs "${2:-$_abs/.env}" "$_abs")" || exit 1
  [[ -n "$_lines" ]] || { echo "BOSS_CONFIG_TARGET_DIRS is not set: no host folder is mounted."; exit 0; }
  while IFS='|' read -r _host _name; do
    echo "$_host -> $BOSS_CONFIG_TARGET_MOUNT_ROOT/$_name"
  done <<< "$_lines"
fi
