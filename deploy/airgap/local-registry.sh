#!/usr/bin/env bash
# A LOCAL REGISTRY INSIDE THE GAP (Phase 6, docs/enterprise/AIR-GAPPED-INSTALL.md).
#
#   deploy/airgap/local-registry.sh start [--addr 127.0.0.1:5000] [--data DIR]
#   deploy/airgap/local-registry.sh stop | status
#
# Runs registry:2.8.3 (the image BOSS already ships for toolchains, and in the bundle) from the
# images import-images.sh loaded: `--pull never`, so it can never reach out. It listens on
# 127.0.0.1:5000 by default; --addr 0.0.0.0:5000 (or the machine's address) serves a cluster's
# nodes. Plain HTTP: point the nodes' container runtime at it as an insecure registry, or put TLS in
# front of it with your internal CA (docs/deploy/KUBERNETES.md §Air-gapped). Data lives in --data
# (default: a Docker volume, boss_airgap_registry).
set -euo pipefail

DOCKER="${BOSS_DOCKER:-docker}"
NAME="boss-airgap-registry"
IMAGE="registry:2.8.3"
ADDR="127.0.0.1:5000"
DATA="boss_airgap_registry"
cmd="${1:-}"; shift || true
while [[ $# -gt 0 ]]; do
  case "$1" in
    --addr) ADDR="${2:?--addr needs HOST:PORT}"; shift 2 ;;
    --data) DATA="${2:?--data needs a directory}"; shift 2 ;;
    *) printf 'local-registry: unknown option %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ "$ADDR" =~ ^[0-9A-Za-z.:-]+:[0-9]{1,5}$ ]] || { printf 'local-registry: --addr must be HOST:PORT\n' >&2; exit 2; }

case "$cmd" in
  start)
    if "$DOCKER" container inspect "$NAME" >/dev/null 2>&1; then
      "$DOCKER" start "$NAME" >/dev/null
    else
      "$DOCKER" image inspect "$IMAGE" >/dev/null 2>&1 ||
        { printf 'local-registry: %s is not loaded; run import-images.sh first (this script never pulls)\n' "$IMAGE" >&2; exit 1; }
      "$DOCKER" run -d --pull never --restart unless-stopped --name "$NAME" \
        -p "$ADDR:5000" -v "$DATA:/var/lib/registry" \
        -e REGISTRY_STORAGE_DELETE_ENABLED=true "$IMAGE" >/dev/null
    fi
    printf 'Local registry %s is serving on %s.\n' "$NAME" "$ADDR" ;;
  stop)
    "$DOCKER" stop "$NAME" >/dev/null 2>&1 || true
    printf 'Local registry %s stopped (its data is kept).\n' "$NAME" ;;
  status)
    if [[ "$("$DOCKER" container inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null || true)" == true ]]; then
      printf 'running\n'
    else
      printf 'stopped\n'; exit 1
    fi ;;
  *) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
