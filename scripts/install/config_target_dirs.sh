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
# A folder is refused unless it is: an absolute path that exists, at least two levels deep,
# made of letters, digits and . _ + - / only, with no hidden (dot) folder in it; not the root,
# not a system tree (/etc, /usr, /var/lib/docker, /run, /System, ...), not your home folder or a
# folder above it, and not BOSS's install folder, a folder inside it or above it. Its resolved
# path (symlinks followed) is what is checked and mounted. At most 8 folders, with distinct
# names.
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
  /usr /var/lib/docker /var/run /var/lib/containerd /snap /System /Library /Applications /cores
  /private/etc /private/var/run /private/var/db /private/var/root)
# Refused as themselves (a folder beneath them is fine).
_BOSS_CT_TOO_WIDE=(/ /var /var/lib /home /Users /opt /srv /mnt /media /tmp /private /private/var
  /private/tmp /Volumes /data)

boss_config_target_raw() {
  local env_file="$1" raw
  raw="$(grep -E '^[[:space:]]*BOSS_CONFIG_TARGET_DIRS=' "$env_file" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
  raw="${raw%%#*}"
  # Quotes and a trailing comment go; spaces only around the commas (a space inside a path is
  # kept, and refused by boss_config_target_problem).
  printf '%s' "$raw" | tr -d "\"'\r" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/[[:space:]]*,[[:space:]]*/,/g'
}

_boss_ct_under() {  # PATH is ROOT or beneath it
  [[ "$1" == "$2" || "$1" == "${2%/}/"* ]]
}

# One folder: prints its resolved path, or the reason on stderr and returns 1.
boss_config_target_problem() {
  local raw="$1" install_abs="$2" home="${3:-${HOME:-}}" real t part depth=0
  [[ "$raw" == /* ]] || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' is not an absolute path." >&2; return 1; }
  [[ "$raw" =~ ^[A-Za-z0-9._+/-]+$ ]] || {
    echo "BOSS_CONFIG_TARGET_DIRS: '$raw' has characters other than letters, digits and . _ + - /." >&2; return 1; }
  [[ -d "$raw" ]] || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' is not an existing folder on this machine. Create it first." >&2; return 1; }
  real="$(cd "$raw" 2>/dev/null && pwd -P)" || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' cannot be opened." >&2; return 1; }
  [[ "$real" =~ ^[A-Za-z0-9._+/-]+$ ]] || {
    echo "BOSS_CONFIG_TARGET_DIRS: '$raw' resolves to a path with other characters ($real)." >&2; return 1; }
  IFS=/ read -r -a _parts <<< "${real#/}"
  for part in ${_parts[@]+"${_parts[@]}"}; do
    [[ -n "$part" ]] || continue
    [[ "$part" != .* ]] || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' is inside a hidden folder ($real)." >&2; return 1; }
    depth=$((depth + 1))
  done
  for t in "${_BOSS_CT_TOO_WIDE[@]}"; do
    [[ "$real" != "$t" ]] || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' ($real) is too wide; give the gateway's own folder, such as /srv/gateway." >&2; return 1; }
  done
  [[ $depth -ge 2 ]] || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' ($real) is too wide; give a folder at least two levels deep, such as /srv/gateway." >&2; return 1; }
  for t in "${_BOSS_CT_SYSTEM_TREES[@]}"; do
    ! _boss_ct_under "$real" "$t" || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' ($real) is in the system tree $t, which BOSS never mounts." >&2; return 1; }
  done
  if [[ -n "$home" ]]; then
    local home_real; home_real="$(cd "$home" 2>/dev/null && pwd -P || printf '%s' "$home")"
    ! _boss_ct_under "$home_real" "$real" || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' ($real) is your home folder or a folder above it; give the gateway's own folder." >&2; return 1; }
  fi
  if [[ -n "$install_abs" ]]; then
    ! _boss_ct_under "$real" "$install_abs" || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' ($real) is inside BOSS's install folder, which is never mounted." >&2; return 1; }
    ! _boss_ct_under "$install_abs" "$real" || { echo "BOSS_CONFIG_TARGET_DIRS: '$raw' ($real) holds BOSS's install folder, which is never mounted." >&2; return 1; }
  fi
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
  local install_abs="$1" env_file="$2" lines out tmp line host name mounts=""
  out="$install_abs/.boss/config-targets.compose.yml"
  lines="$(boss_config_target_dirs "$env_file" "$install_abs")" || return 1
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
