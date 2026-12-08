#!/usr/bin/env bash
# Windows (Git Bash with Docker Desktop): the host shims. No-op elsewhere. scripts/install/windows/env.sh
case "$(uname -s 2>/dev/null)" in MINGW*|MSYS*|CYGWIN*|Windows)
  _bw_env="$(dirname "${BASH_SOURCE[0]:-$0}")/windows/env.sh"; [ ! -f "$_bw_env" ] || . "$_bw_env"; unset _bw_env ;; esac
# The host self-installer (BOSS fixes itself, docs/product/BOSS_FIXES_ITSELF.md §6.5). `boss
# self-fix …` runs this; it needs python3 and nothing else on the host.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 "$here/self_fix_installer.py" "$@"
