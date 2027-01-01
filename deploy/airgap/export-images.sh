#!/usr/bin/env bash
# THE AIR-GAP BUNDLE, ON THE CONNECTED SIDE (Phase 6, docs/enterprise/AIR-GAPPED-INSTALL.md).
#
#   deploy/airgap/export-images.sh --out DIR [--tag TAG] [--no-pull] [--only-core] [--source]
#
# Writes into DIR everything an install inside the gap needs from outside:
#   boss-images.tar   every image of deploy/airgap/images.txt (`docker save`)
#   images.txt        the exact references in the tar, one per line
#   boss-source.bundle  with --source: this checkout as a git bundle (HEAD), for install.sh
#   boss-chart.tgz    the Helm chart (when helm is on PATH)
#   SHA256SUMS        a checksum of each file above; import-images.sh refuses a bundle that fails it
#
# BOSS's own images (boss-community-*) are the ones this machine built with install.sh, tagged
# --tag (default: boss-community, the installer's tag); they are never pulled. The third-party
# images are pulled here (pinned tags) unless --no-pull, when they must already be present.
# --only-core leaves out the optional ones (mailpit, registry, infisical, redis, runner).
# Nothing is pushed anywhere, and nothing here reads a credential.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "$HERE/../.." && pwd -P)"
OUT=""
TAG="boss-community"
PULL=1
CORE_ONLY=0
SOURCE=0
DOCKER="${BOSS_DOCKER:-docker}"
# Optional services (compose profiles mail, toolchains, secrets, runner): --only-core skips them.
OPTIONAL_RE='^(axllent/mailpit|registry|infisical/infisical|redis|boss-community-runner):'

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) OUT="${2:?--out needs a directory}"; shift 2 ;;
    --tag) TAG="${2:?--tag needs a value}"; shift 2 ;;
    --no-pull) PULL=0; shift ;;
    --only-core) CORE_ONLY=1; shift ;;
    --source) SOURCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'export-images: unknown option %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ -n "$OUT" ]] || { printf 'export-images: --out DIR is required\n' >&2; exit 2; }
[[ "$TAG" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || { printf 'export-images: not a valid image tag: %s\n' "$TAG" >&2; exit 2; }
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd -P)"

images=()
while IFS= read -r line; do
  line="${line%%#*}"
  line="$(printf '%s' "$line" | tr -d '[:space:]')"
  [[ -n "$line" ]] || continue
  ref="${line//\{tag\}/$TAG}"
  if [[ "$CORE_ONLY" -eq 1 ]] && [[ "$ref" =~ $OPTIONAL_RE ]]; then continue; fi
  images+=("$ref")
done < "$HERE/images.txt"
[[ ${#images[@]} -gt 0 ]] || { printf 'export-images: %s lists no image\n' "$HERE/images.txt" >&2; exit 1; }

missing=()
for ref in "${images[@]}"; do
  if "$DOCKER" image inspect "$ref" >/dev/null 2>&1; then continue; fi
  if [[ "$ref" == boss-community-* ]]; then
    missing+=("$ref (build it with ./install.sh on this machine, or pass the --tag it was built with)")
  elif [[ "$PULL" -eq 1 ]]; then
    printf '  pulling %s\n' "$ref"
    "$DOCKER" pull "$ref" >/dev/null || missing+=("$ref (the pull failed)")
  else
    missing+=("$ref (not present, and --no-pull was given)")
  fi
done
if [[ ${#missing[@]} -gt 0 ]]; then
  printf 'export-images: these images are missing, so no bundle was written:\n' >&2
  printf '  %s\n' "${missing[@]}" >&2
  exit 1
fi

printf '%s\n' "${images[@]}" > "$OUT/images.txt"
printf '  saving %d images to %s/boss-images.tar\n' "${#images[@]}" "$OUT"
"$DOCKER" save -o "$OUT/boss-images.tar" "${images[@]}"
files=(boss-images.tar images.txt)

if [[ "$SOURCE" -eq 1 ]]; then
  git -C "$ROOT" bundle create "$OUT/boss-source.bundle" HEAD >/dev/null 2>&1 ||
    { printf 'export-images: git bundle of %s failed\n' "$ROOT" >&2; exit 1; }
  files+=(boss-source.bundle)
fi
if command -v helm >/dev/null 2>&1; then
  tmp="$(mktemp -d)"
  if helm package "$ROOT/deploy/helm/boss" --destination "$tmp" >/dev/null 2>&1; then
    mv "$tmp"/boss-*.tgz "$OUT/boss-chart.tgz"
    files+=(boss-chart.tgz)
  fi
  rm -rf "$tmp"
fi

sha() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }
(cd "$OUT" && sha "${files[@]}" > SHA256SUMS)
printf 'Bundle written to %s: %s, SHA256SUMS.\n' "$OUT" "${files[*]}"
printf 'Carry the directory across the gap, then run deploy/airgap/import-images.sh --bundle DIR there.\n'
