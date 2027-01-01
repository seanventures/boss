#!/usr/bin/env bash
# Sign a pushed BOSS image by digest with cosign, attach its CycloneDX SBOM as a signed
# attestation, then verify both the way a user does (verify-release.sh --image).
#
#   sign-image.sh --ref REGISTRY/NAME@sha256:... --sbom boss-image-NAME.cdx.json
#                 [--key cosign.key --pub cosign.pub]   (dry run: an ephemeral key, no Rekor upload)
#                 [--insecure-registry]                 (a job-local registry over plain HTTP)
#
# Without --key it signs keyless: Sigstore issues a short-lived certificate for this workflow's
# GitHub OIDC identity and records the signature in the public Rekor log. No key or secret exists.
# COSIGN (env) or `cosign` on PATH.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REF=""; SBOM=""; KEY=""; PUB=""; INSECURE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref) REF="${2:?}"; shift 2 ;;
    --sbom) SBOM="${2:?}"; shift 2 ;;
    --key) KEY="${2:?}"; shift 2 ;;
    --pub) PUB="${2:?}"; shift 2 ;;
    --insecure-registry) INSECURE=1; shift ;;
    -h|--help) sed -n 2,11p "$0"; exit 0 ;;
    *) echo "sign-image.sh: unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ "$REF" == *@sha256:* ]] || { echo "sign-image.sh: --ref must name a digest (…@sha256:…), never a tag" >&2; exit 2; }
[[ -f "$SBOM" ]] || { echo "sign-image.sh: SBOM not found: $SBOM" >&2; exit 2; }
[[ -z "$KEY" || -f "$PUB" ]] || { echo "sign-image.sh: --key needs --pub" >&2; exit 2; }
COSIGN="${COSIGN:-$(command -v cosign || true)}"
[[ -x "$COSIGN" ]] || { echo "sign-image.sh: cosign not found" >&2; exit 2; }

common=(--yes)
verify_args=()
if [[ "$INSECURE" -eq 1 ]]; then
  common+=(--allow-insecure-registry --allow-http-registry)
  verify_args+=(--insecure-registry)
fi
if [[ -n "$KEY" ]]; then
  common+=(--key "$KEY" --tlog-upload=false)
  verify_args+=(--key "$PUB")
fi

"$COSIGN" sign "${common[@]}" "$REF"
"$COSIGN" attest "${common[@]}" --type cyclonedx --predicate "$SBOM" "$REF"
echo "signed and attested $REF"

"$HERE/verify-release.sh" --image "$REF" "${verify_args[@]}"
