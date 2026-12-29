#!/usr/bin/env bash
# Tag a release only when the tree is that release (scripts/version_stamps.py).
#
#   scripts/release-tag.sh v1.5.6            # tags HEAD (annotated) after the checks pass
#   scripts/release-tag.sh v1.5.6 --push     # ... and pushes the tag to origin
#
# Refuses unless: the tag is v + VERSION, every version stamp equals VERSION, the release notes
# for it exist, the work tree is clean, and the tag does not exist yet. Stamp a new release first
# with `python3 scripts/version_stamps.py set X.Y.Z`, then commit and merge that change.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="${1:-}"
PUSH="${2:-}"
if [[ ! "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$ ]]; then
  echo "usage: scripts/release-tag.sh vX.Y.Z [--push]" >&2
  exit 2
fi
cd "$ROOT"
python3 scripts/version_stamps.py check-tag "$TAG"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "release-tag: the work tree has uncommitted changes; tag a committed tree" >&2
  exit 1
fi
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  echo "release-tag: $TAG already exists; a published tag is never moved" >&2
  exit 1
fi
git tag -a "$TAG" -m "BOSS Community ${TAG#v}"
echo "tagged $TAG at $(git rev-parse --short HEAD)"
if [ "$PUSH" = "--push" ]; then
  git push origin "refs/tags/$TAG"
fi
