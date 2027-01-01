#!/usr/bin/env bash
# VALIDATE THE HELM CHART OFFLINE (Phase 6; CI's deploy job runs this). No cluster is touched.
#
#   deploy/helm/validate.sh            # needs helm and kubeconform on PATH
#
# For every supported combination of values files: `helm lint --strict`, `helm template`, and
# kubeconform (strict, against the Kubernetes version below) on the rendered manifests. KEDA's
# ScaledObject/TriggerAuthentication are CRDs with no schema in kubeconform's default set; they
# are skipped by kind, never ignored wholesale.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
CHART="$HERE/boss"
K8S_VERSION="${BOSS_KUBE_VERSION:-1.30.0}"
command -v helm >/dev/null || { echo "validate: helm is not on PATH" >&2; exit 2; }
command -v kubeconform >/dev/null || { echo "validate: kubeconform is not on PATH" >&2; exit 2; }

combos=(
  ""
  "values-ha.yaml"
  "values-size-8gb.yaml"
  "values-size-16gb.yaml"
  "values-size-32gb.yaml"
  "values-size-16gb.yaml ci/all-components-values.yaml"
  "values-size-16gb.yaml values-airgapped.yaml"
  "values-size-32gb.yaml values-airgapped.yaml ci/all-components-values.yaml"
)
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
i=0
for combo in "${combos[@]}"; do
  args=()
  for f in $combo; do args+=(-f "$CHART/$f"); done
  label="${combo:-values.yaml}"
  helm lint --strict "$CHART" ${args[@]+"${args[@]}"} >/dev/null ||
    { echo "validate: helm lint failed for: $label" >&2; helm lint --strict "$CHART" ${args[@]+"${args[@]}"} >&2; exit 1; }
  helm template boss "$CHART" --namespace boss ${args[@]+"${args[@]}"} > "$out/$i.yaml"
  kubeconform -strict -summary -kubernetes-version "$K8S_VERSION" \
    -skip ScaledObject,TriggerAuthentication "$out/$i.yaml" ||
    { echo "validate: kubeconform failed for: $label" >&2; exit 1; }
  echo "ok: $label"
  i=$((i + 1))
done
echo "The chart lints, renders and validates for ${#combos[@]} value combinations."
