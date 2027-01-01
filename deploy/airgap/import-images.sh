#!/usr/bin/env bash
# THE AIR-GAP BUNDLE, INSIDE THE GAP (Phase 6, docs/enterprise/AIR-GAPPED-INSTALL.md).
#
#   deploy/airgap/import-images.sh --bundle DIR [--registry HOST:PORT] [--chart-tag TAG]
#
#   1. checks every file of the bundle against its SHA256SUMS (a file that fails: nothing loaded);
#   2. `docker load`s boss-images.tar into this machine's Docker (enough for a single-VM install:
#      then run install.sh with BOSS_PRELOADED_IMAGES=1);
#   3. with --registry, tags every image into that registry and pushes it there (Kubernetes:
#      values-airgapped.yaml reads them from it). BOSS's own images are also tagged --chart-tag
#      (default: this tree's VERSION, the chart's appVersion), the tag the Helm chart asks for.
#
# NO OUTBOUND CALL: nothing is pulled, ever, and a public registry (Docker Hub, ghcr.io, quay.io,
# gcr.io, ECR Public, MCR, registry.k8s.io) is refused as --registry. Nothing reads a credential:
# a registry that needs a login is `docker login`-ed by you beforehand.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "$HERE/../.." && pwd -P)"
BUNDLE=""
REGISTRY=""
CHART_TAG=""
DOCKER="${BOSS_DOCKER:-docker}"

usage() { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle) BUNDLE="${2:?--bundle needs a directory}"; shift 2 ;;
    --registry) REGISTRY="${2:?--registry needs HOST:PORT}"; shift 2 ;;
    --chart-tag) CHART_TAG="${2:?--chart-tag needs a value}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'import-images: unknown option %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ -n "$BUNDLE" && -d "$BUNDLE" ]] || { printf 'import-images: --bundle DIR (the directory export-images.sh wrote) is required\n' >&2; exit 2; }
BUNDLE="$(cd "$BUNDLE" && pwd -P)"
for f in SHA256SUMS boss-images.tar images.txt; do
  [[ -f "$BUNDLE/$f" ]] || { printf 'import-images: %s is missing from the bundle\n' "$f" >&2; exit 1; }
done

REGISTRY="${REGISTRY%/}"
if [[ -n "$REGISTRY" ]]; then
  host="${REGISTRY%%/*}"
  host_only="${host%%:*}"
  case "$host_only" in
    docker.io|index.docker.io|registry-1.docker.io|ghcr.io|quay.io|gcr.io|*.gcr.io|*.pkg.dev|public.ecr.aws|mcr.microsoft.com|registry.k8s.io|k8s.gcr.io)
      printf 'import-images: %s is a public registry; an air-gapped install pushes only to a registry inside the boundary.\n' "$host_only" >&2
      exit 2 ;;
  esac
  [[ "$REGISTRY" =~ ^[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[a-z0-9._/-]+)?$ ]] ||
    { printf 'import-images: not a registry address: %s (HOST:PORT, optionally /path)\n' "$REGISTRY" >&2; exit 2; }
fi
if [[ -z "$CHART_TAG" && -f "$ROOT/VERSION" ]]; then
  CHART_TAG="$(tr -d '[:space:]' < "$ROOT/VERSION")"
fi

check() { if command -v sha256sum >/dev/null 2>&1; then sha256sum -c "$@"; else shasum -a 256 -c "$@"; fi; }
if ! (cd "$BUNDLE" && check SHA256SUMS >/dev/null 2>&1); then
  printf 'import-images: the bundle does not match its SHA256SUMS (damaged or changed in transit); nothing was loaded.\n' >&2
  exit 1
fi
printf '  checksums match\n'

"$DOCKER" load -i "$BUNDLE/boss-images.tar" >/dev/null
printf '  loaded %s\n' "$BUNDLE/boss-images.tar"

images=()
while IFS= read -r ref; do
  ref="$(printf '%s' "$ref" | tr -d '[:space:]')"
  [[ -n "$ref" ]] && images+=("$ref")
done < "$BUNDLE/images.txt"
for ref in "${images[@]}"; do
  "$DOCKER" image inspect "$ref" >/dev/null 2>&1 ||
    { printf 'import-images: %s is listed but was not in the tar\n' "$ref" >&2; exit 1; }
done

if [[ -n "$REGISTRY" ]]; then
  for ref in "${images[@]}"; do
    targets=("$REGISTRY/$ref")
    # BOSS's own images (not the database image, whose tag is its Postgres version).
    if [[ "$ref" == boss-community-* && "$ref" != boss-community-db:* && -n "$CHART_TAG" ]]; then
      name="${ref%:*}"
      [[ "$ref" == "$name:$CHART_TAG" ]] || targets+=("$REGISTRY/$name:$CHART_TAG")
    fi
    for target in "${targets[@]}"; do
      "$DOCKER" tag "$ref" "$target"
      "$DOCKER" push "$target" >/dev/null
      printf '  pushed %s\n' "$target"
    done
  done
fi
printf 'Imported %d images%s.\n' "${#images[@]}" "${REGISTRY:+ and pushed them to $REGISTRY}"
