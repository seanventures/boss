# shellcheck shell=bash
# BOSS on Windows: the host layer for Git Bash with Docker Desktop.
#
# BOSS itself runs in Linux containers. On Windows, Docker Desktop provides them, the same way it
# does on a Mac. What differs is the host side: the installer and the `boss` command are bash
# scripts that call python3 and docker, and Git for Windows' bash differs from Linux's in four
# ways that matter here. Sourcing this file fixes them for this shell and every child:
#
#   1. `python3` is often the Microsoft Store stub, which prints a message and fails. The shim
#      runs the real Python, and its sitecustomize writes LF, not CRLF: Windows Python prints
#      "\r\n", and `$(python3 ...)` would then carry a stray "\r" into every value.
#   2. Git Bash rewrites any argument that looks like a POSIX path before a Windows program sees
#      it, so `docker exec api cat /etc/hosts` reaches Docker as `C:/Program Files/Git/etc/hosts`.
#      The docker shim turns that off and converts only real host paths (/c/...).
#   3. `uname -s` says MINGW64_NT-10.0-xxxxx. The shim says `Windows`, which the scripts test for.
#   4. Windows 11 has its own `sudo`. BOSS never needs it on Windows (Docker Desktop needs no
#      root), so the shim refuses instead of opening an elevation prompt.
#
# Sourced by install.sh, scripts/install/boss.sh and the lifecycle scripts. A no-op elsewhere,
# and a no-op the second time.

case "$(command uname -s 2>/dev/null)" in
  MINGW*|MSYS*|CYGWIN*|Windows) ;;
  *) return 0 2>/dev/null || exit 0 ;;
esac
_bw_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Loaded already (exported by a parent): only the PATH can be lost, because Git for Windows'
# bin\bash.exe, which Windows programs start, puts its own directories first again.
if [ -n "${BOSS_WINDOWS_ENV:-}" ]; then
  case ":$PATH:" in
    ":$_bw_dir/bin:"*) ;;
    *) export PATH="$_bw_dir/bin:$PATH" ;;
  esac
  unset _bw_dir
  return 0
fi

# The real Python: the first python.exe on PATH that runs (the Store stub does not), else the
# py launcher's. An explicit BOSS_WINDOWS_PYTHON wins.
_bw_find_python() {
  local candidate
  if [ -n "${BOSS_WINDOWS_PYTHON:-}" ]; then printf '%s\n' "$BOSS_WINDOWS_PYTHON"; return 0; fi
  while IFS= read -r candidate; do
    case "$candidate" in */WindowsApps/*) continue ;; esac
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
      printf '%s\n' "$candidate"; return 0
    fi
  done < <(type -ap python.exe python3.exe python 2>/dev/null)
  if command -v py >/dev/null 2>&1; then
    candidate="$(py -3 -c 'import sys; print(sys.executable)' 2>/dev/null | tr -d '\r')"
    if [ -n "$candidate" ]; then cygpath -u "$candidate"; return 0; fi
  fi
  return 1
}

_bw_find_docker() {
  local candidate
  if [ -n "${BOSS_WINDOWS_DOCKER:-}" ]; then printf '%s\n' "$BOSS_WINDOWS_DOCKER"; return 0; fi
  while IFS= read -r candidate; do
    case "$candidate" in "$_bw_dir"/*) continue ;; esac
    printf '%s\n' "$candidate"; return 0
  done < <(type -ap docker.exe docker 2>/dev/null)
  for candidate in "/c/Program Files/Docker/Docker/resources/bin/docker.exe"; do
    [ -x "$candidate" ] && { printf '%s\n' "$candidate"; return 0; }
  done
  return 1
}

BOSS_WINDOWS_PYTHON="$(_bw_find_python || true)"
BOSS_WINDOWS_DOCKER="$(_bw_find_docker || true)"
export BOSS_WINDOWS_PYTHON BOSS_WINDOWS_DOCKER
export BOSS_WINDOWS_ENV=1
# Git for Windows' bash, for what Windows itself starts (boss.cmd, the self-fix watcher's task).
_bw_root="$(cygpath -w /)"
BOSS_WINDOWS_BASH="${_bw_root%\\}\\bin\\bash.exe"
unset _bw_root
export BOSS_WINDOWS_BASH
export BOSS_WINDOWS_SHIMS="$_bw_dir/bin"
export BOSS_WINDOWS_PYSHIM="$_bw_dir/pyshim"
export PATH="$_bw_dir/bin:$PATH"

# Python: UTF-8 everywhere (the installer prints ✓ and reads UTF-8 files), whatever the console
# code page is.
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

# mktemp's paths must be drive paths (/c/...), which the shims convert, never /tmp, which only
# Git Bash understands. (`cygpath -u "$TEMP"` answers /tmp, Git Bash's mount for it, so the
# drive path is spelled out.)
if [ -n "${TEMP:-}" ]; then
  _bw_tmp="$(cygpath -m "$TEMP")"
  case "$_bw_tmp" in
    [A-Za-z]:/*) TMPDIR="/$(printf '%s' "${_bw_tmp:0:1}" | tr '[:upper:]' '[:lower:]')${_bw_tmp:2}"; export TMPDIR ;;
  esac
  unset _bw_tmp
fi

# Compose's stand-in for "no file" is /dev/null, which Docker on Windows cannot stat. An empty
# file in Windows form (Compose reads environment values as written).
BOSS_EMPTY_FILE="$(cygpath -m "$_bw_dir/empty")"
export BOSS_EMPTY_FILE

# The Docker CLI: no "What's next" hints in scripted output.
export DOCKER_CLI_HINTS=false

unset -f _bw_find_python _bw_find_docker
unset _bw_dir
