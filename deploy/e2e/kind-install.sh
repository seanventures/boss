#!/usr/bin/env bash
# THE KUBERNETES REFERENCE DEPLOYMENT, INSTALLED (Phase 6 exit; workflow deploy-e2e, job kind).
#
#   deploy/e2e/kind-install.sh [--images TAR] [--keep]
#
# On a fresh kind cluster: load BOSS's images (TAR: a `docker save` of them, else the local
# Docker's), create the namespace (Pod Security "privileged": the fenced pods need NET_ADMIN) and
# the Secrets the chart references (random values, generated here and never printed), then
# `helm install` the chart with the smallest profile (values-size-8gb.yaml + ci/kind-values.yaml),
# wait for EVERY pod to be ready, call the API's /health through a port-forward, and
# `helm uninstall`. On failure it prints each pod's state, events and recent logs.
# Needs: kind, kubectl, helm, docker, openssl. No model and no credential of any real service.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT="$(cd "$HERE/../.." && pwd -P)"
CHART="$ROOT/deploy/helm/boss"
CLUSTER="${BOSS_KIND_CLUSTER:-boss-e2e}"
NS=boss
RELEASE=boss
IMAGES=""
KEEP=0
WAIT="${BOSS_KIND_WAIT:-900s}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --images) IMAGES="${2:?--images needs a tar}"; shift 2 ;;
    --keep) KEEP=1; shift ;;
    *) echo "kind-install: unknown option $1" >&2; exit 2 ;;
  esac
done
VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION")"

diagnose() {
  echo "::group::pods" ; kubectl -n "$NS" get pods -o wide || true; echo "::endgroup::"
  echo "::group::events"; kubectl -n "$NS" get events --sort-by=.lastTimestamp | tail -80 || true; echo "::endgroup::"
  for pod in $(kubectl -n "$NS" get pods -o name 2>/dev/null); do
    echo "::group::$pod"
    kubectl -n "$NS" describe "$pod" | sed -n '/^Containers:/,/^Volumes:/p' | grep -E "State|Reason|Exit Code|Ready|Restart" || true
    kubectl -n "$NS" logs "$pod" --all-containers --tail=60 2>&1 || true
    kubectl -n "$NS" logs "$pod" --all-containers --previous --tail=40 2>/dev/null || true
    echo "::endgroup::"
  done
}
cleanup() {
  rc=$?
  [[ $rc -eq 0 ]] || diagnose
  [[ -z "${PF_PID:-}" ]] || kill "$PF_PID" 2>/dev/null || true
  if [[ "$KEEP" -eq 0 ]]; then kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true; fi
  exit $rc
}
trap cleanup EXIT

kind create cluster --name "$CLUSTER" --wait 120s
if [[ -n "$IMAGES" ]]; then
  kind load image-archive "$IMAGES" --name "$CLUSTER"
else
  for image in api worker egress mcp-tools web; do
    kind load docker-image "boss-community-$image:$VERSION" --name "$CLUSTER"
  done
  kind load docker-image "boss-community-db:pg16.16-vector0.8.1-age1.6.0" --name "$CLUSTER"
fi

kubectl create namespace "$NS"
kubectl label namespace "$NS" pod-security.kubernetes.io/enforce=privileged

rand() { openssl rand -hex "${1:-24}"; }
DB_PW="$(rand)"; APP_PW="$(rand)"
kubectl -n "$NS" create secret generic boss-credentials \
  --from-literal=BOSS_CONSOLE_SESSION_SECRET="$(rand 32)" \
  --from-literal=BOSS_API_KEY="$(rand)" \
  --from-literal=BOSS_WORKER_API_KEY="$(rand)" \
  --from-literal=BOSS_EGRESS_SERVICE_KEY="$(rand 32)" \
  --from-literal=BOSS_KG_MCP_HTTP_TOKEN="$(rand)" \
  --from-literal=BOSS_MCP_TOOLS_TOKEN="$(rand)" \
  --from-literal=BOSS_BUILD_SERVICES_PASSWORD="$(rand)" \
  --from-literal=BOSS_DB_PASSWORD="$DB_PW" \
  --from-literal=BOSS_APP_DB_PASSWORD="$APP_PW" \
  --from-literal=BOSS_SELFTEST_DB_PASSWORD="$(rand)" \
  --from-literal=BOSS_BACKUP_DB_PASSWORD="$(rand)" \
  --from-literal=BOSS_KMS_MASTER_KEY="$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n')" >/dev/null
kubectl -n "$NS" create secret generic boss-postgres-credentials \
  --from-literal=database-url="postgresql+psycopg://boss_app:${APP_PW}@${RELEASE}-postgres:5432/boss" \
  --from-literal=owner-url="postgresql+psycopg://boss:${DB_PW}@${RELEASE}-postgres:5432/boss" >/dev/null
MK_DIR="$(mktemp -d)"; openssl rand -base64 32 | tr -d '\n' > "$MK_DIR/master.key"
kubectl -n "$NS" create secret generic boss-master-key --from-file=master.key="$MK_DIR/master.key" >/dev/null
rm -rf "$MK_DIR"
unset DB_PW APP_PW

helm install "$RELEASE" "$CHART" --namespace "$NS" \
  -f "$CHART/values-size-8gb.yaml" -f "$CHART/ci/kind-values.yaml"

# Every pod ready (Deployments and the Postgres StatefulSet).
deadline=$(( $(date +%s) + ${WAIT%s} ))
until [[ "$(kubectl -n "$NS" get pods --no-headers 2>/dev/null | wc -l)" -gt 0 ]] &&
      kubectl -n "$NS" wait --for=condition=Ready pods --all --timeout=20s >/dev/null 2>&1; do
  if [[ $(date +%s) -gt $deadline ]]; then echo "kind-install: not every pod was ready within $WAIT" >&2; exit 1; fi
  kubectl -n "$NS" get pods --no-headers | awk '{print "  " $1, $2, $3, $4}'
  sleep 20
done
kubectl -n "$NS" get pods -o wide
echo "kind-install: every pod is ready"

API_SVC="$(kubectl -n "$NS" get svc -l app.kubernetes.io/component=api -o name | grep -v metrics | head -1)"
kubectl -n "$NS" port-forward "$API_SVC" 18000:80 >/dev/null 2>&1 &
PF_PID=$!
for _ in $(seq 1 30); do
  if body="$(curl -fsS --max-time 5 http://127.0.0.1:18000/health 2>/dev/null)"; then break; fi
  sleep 2
done
[[ -n "${body:-}" ]] || { echo "kind-install: the API's /health did not answer through the port-forward" >&2; exit 1; }
echo "kind-install: /health answered: $(printf '%s' "$body" | head -c 300)"
kill "$PF_PID" 2>/dev/null || true; PF_PID=""

helm uninstall "$RELEASE" --namespace "$NS" --wait --timeout 5m
echo "kind-install: installed, every pod ready, /health answered, uninstalled"
