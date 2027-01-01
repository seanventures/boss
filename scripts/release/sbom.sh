#!/usr/bin/env bash
# CycloneDX SBOMs for a BOSS release, written with syft (pinned in install-tools.sh).
#
#   sbom.sh --out DIR --version V source              the whole checkout, lockfiles included
#                                                     (pnpm-lock.yaml, Cargo.lock, go.sum, pins)
#   sbom.sh --out DIR --version V packages            one SBOM per shipped package directory
#                                                     (scripts/release/release_plan.py packages);
#                                                     pnpm workspace members via pnpm_sbom.py
#   sbom.sh --out DIR --version V image NAME REF      one built image, OS packages included
#
# Files: boss-source.cdx.json, boss-package-<name>.cdx.json, boss-image-<name>.cdx.json.
# SYFT (env) or `syft` on PATH. Installs nothing, contacts nothing beyond what syft reads locally
# (the image is read from the local Docker daemon: docker:REF).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "$HERE/../.." && pwd -P)"
OUT=""
VERSION=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) OUT="${2:?--out needs a path}"; shift 2 ;;
    --version) VERSION="${2:?--version needs a value}"; shift 2 ;;
    -h|--help) sed -n 2,13p "$0"; exit 0 ;;
    *) break ;;
  esac
done
[[ -n "$OUT" && -n "$VERSION" && $# -ge 1 ]] || { echo "usage: sbom.sh --out DIR --version V source|packages|image NAME REF" >&2; exit 2; }
SYFT="${SYFT:-$(command -v syft || true)}"
[[ -x "$SYFT" ]] || { echo "sbom.sh: syft not found (scripts/release/install-tools.sh --bin-dir DIR syft)" >&2; exit 2; }
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd -P)"
export SYFT_CHECK_FOR_APP_UPDATE=false

# Test fixtures, examples and app templates are not part of the product.
EXCLUDES=(--exclude './**/node_modules/**' --exclude './**/tests/**' --exclude './**/test/**'
  --exclude './**/fixtures/**' --exclude './examples/**' --exclude './templates/**'
  --exclude './bench/**' --exclude './evals/**' --exclude './docs/**' --exclude './**/.git/**'
  --exclude './**/target/**')

scan_dir() {  # dir name outfile
  ( cd "$1" && "$SYFT" scan "dir:." --quiet --source-name "$2" --source-version "$VERSION" \
      "${EXCLUDES[@]}" -o "cyclonedx-json@1.6=$3" )
  check "$3"
}

check() {  # a CycloneDX document with a components array
  python3 - "$1" <<'PY'
import json, sys
p = sys.argv[1]
d = json.load(open(p, encoding="utf-8"))
assert d.get("bomFormat") == "CycloneDX", f"{p}: not CycloneDX"
n = len(d.get("components") or [])
print(f"{p.rsplit('/', 1)[-1]}: CycloneDX {d.get('specVersion')}, {n} components")
PY
}

case "$1" in
  source)
    scan_dir "$ROOT" "boss" "$OUT/boss-source.cdx.json"
    ;;
  packages)
    python3 "$HERE/release_plan.py" packages | python3 -c '
import json, sys
for p in json.load(sys.stdin):
    print(p["name"], p["path"])' | while read -r name path; do
      if [[ -f "$ROOT/$path/package.json" && ! -f "$ROOT/$path/pnpm-lock.yaml" && ! -f "$ROOT/$path/package-lock.json" ]]; then
        # A pnpm workspace member: its versions are in the root lockfile, which syft reads as
        # the whole workspace. Resolve this package's own closure from it instead.
        python3 "$HERE/pnpm_sbom.py" "$path" "$OUT/boss-package-$name.cdx.json" --version "$VERSION"
        check "$OUT/boss-package-$name.cdx.json"
      else
        scan_dir "$ROOT/$path" "boss-$name" "$OUT/boss-package-$name.cdx.json"
      fi
    done
    ;;
  image)
    [[ $# -eq 3 ]] || { echo "usage: sbom.sh --out DIR --version V image NAME REF" >&2; exit 2; }
    "$SYFT" scan "docker:$3" --quiet --source-name "boss-community-$2" --source-version "$VERSION" \
      -o "cyclonedx-json@1.6=$OUT/boss-image-$2.cdx.json"
    check "$OUT/boss-image-$2.cdx.json"
    ;;
  *) echo "sbom.sh: unknown kind: $1" >&2; exit 2 ;;
esac
