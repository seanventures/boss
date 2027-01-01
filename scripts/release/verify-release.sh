#!/usr/bin/env bash
# Verify a BOSS release before you install it. Fails closed.
#
# Release files (download every asset of the GitHub release into one directory):
#   verify-release.sh --dir DIR [--signature auto|cosign|gh|skip] [--strict]
#     1. SHA256SUMS is signed by this repository's release workflow on a v* tag:
#          cosign: SHA256SUMS.sigstore.json, Sigstore keyless (certificate identity below)
#          gh:     the GitHub artifact attestation (gh attestation verify)
#          auto:   cosign when installed, else gh; neither installed is a failure
#          skip:   checksums only (a local or pull-request build has no signature)
#     2. every file SHA256SUMS lists is present and matches; --strict also refuses a file in DIR
#        that SHA256SUMS does not list (signature files excepted)
#
# A published image (only when the project publishes images; see docs/security/SUPPLY_CHAIN.md):
#   verify-release.sh --image REGISTRY/NAME@sha256:... [--key cosign.pub] [--insecure-registry]
#     the cosign signature and the signed CycloneDX SBOM attestation, same identity rule
#
# --repo OWNER/REPO (default seanventures/boss) and --ref-regexp (default refs/tags/v.+) set the
# identity: https://github.com/OWNER/REPO/.github/workflows/release.yml@<ref>, issued by
# https://token.actions.githubusercontent.com.
set -euo pipefail

DIR=""; IMAGE=""; SIGNATURE="${BOSS_RELEASE_SIGNATURE:-auto}"; STRICT=0
KEY=""; INSECURE=0
REPO="${BOSS_RELEASE_REPO:-seanventures/boss}"
REF_RE='refs/tags/v.+'
ISSUER="https://token.actions.githubusercontent.com"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DIR="${2:?--dir needs a path}"; shift 2 ;;
    --image) IMAGE="${2:?--image needs a reference}"; shift 2 ;;
    --signature) SIGNATURE="${2:?--signature needs auto|cosign|gh|skip}"; shift 2 ;;
    --strict) STRICT=1; shift ;;
    --key) KEY="${2:?--key needs a path}"; shift 2 ;;
    --insecure-registry) INSECURE=1; shift ;;
    --repo) REPO="${2:?--repo needs OWNER/REPO}"; shift 2 ;;
    --ref-regexp) REF_RE="${2:?--ref-regexp needs a pattern}"; shift 2 ;;
    -h|--help) sed -n 2,21p "$0"; exit 0 ;;
    *) echo "verify-release.sh: unknown option: $1" >&2; exit 2 ;;
  esac
done
case "$SIGNATURE" in auto|cosign|gh|skip) ;; *) echo "verify-release.sh: --signature must be auto, cosign, gh or skip" >&2; exit 2 ;; esac
[[ -n "$DIR" || -n "$IMAGE" ]] || { echo "verify-release.sh: give --dir or --image" >&2; exit 2; }

IDENTITY_RE="^https://github\\.com/${REPO//./\\.}/\\.github/workflows/release\\.yml@${REF_RE}\$"
COSIGN="${COSIGN:-$(command -v cosign || true)}"

fail() { echo "verify-release.sh: $*" >&2; exit 1; }

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'; else shasum -a 256 "$1" | awk '{print $1}'; fi
}

verify_dir() {
  local sums="$DIR/SHA256SUMS" how="$SIGNATURE"
  [[ -f "$sums" ]] || fail "no SHA256SUMS in $DIR"
  if [[ "$how" == auto ]]; then
    if [[ -x "$COSIGN" ]]; then how=cosign
    elif command -v gh >/dev/null 2>&1; then how=gh
    else fail "neither cosign nor gh is installed; install one, or pass --signature skip to check checksums only"
    fi
  fi
  case "$how" in
    cosign)
      [[ -x "$COSIGN" ]] || fail "cosign is not installed"
      [[ -f "$DIR/SHA256SUMS.sigstore.json" ]] || fail "no SHA256SUMS.sigstore.json in $DIR"
      "$COSIGN" verify-blob --bundle "$DIR/SHA256SUMS.sigstore.json" \
        --certificate-identity-regexp "$IDENTITY_RE" --certificate-oidc-issuer "$ISSUER" \
        "$sums" >/dev/null 2>&1 || fail "the cosign signature on SHA256SUMS does not verify for $IDENTITY_RE"
      echo "SHA256SUMS: cosign keyless signature verified ($REPO release workflow)"
      ;;
    gh)
      gh attestation verify "$sums" --repo "$REPO" \
        --signer-workflow "$REPO/.github/workflows/release.yml" >/dev/null 2>&1 \
        || fail "the GitHub attestation for SHA256SUMS does not verify for $REPO's release workflow"
      echo "SHA256SUMS: GitHub artifact attestation verified ($REPO release workflow)"
      ;;
    skip) echo "SHA256SUMS: signature not checked (--signature skip)" ;;
  esac

  local listed=0 name want got
  declare -a names=()
  while read -r want name; do
    [[ -n "${want:-}" ]] || continue
    name="${name#\*}"
    case "$name" in /*|*..*) fail "SHA256SUMS names a path outside the directory: $name" ;; esac
    [[ -f "$DIR/$name" ]] || fail "missing: $name"
    got="$(sha256_of "$DIR/$name")"
    [[ "$got" == "$want" ]] || fail "SHA-256 mismatch: $name"
    names+=("$name"); listed=$((listed + 1))
  done < "$sums"
  [[ "$listed" -gt 0 ]] || fail "SHA256SUMS lists no files"
  if [[ "$STRICT" -eq 1 ]]; then
    local f base
    for f in "$DIR"/*; do
      base="$(basename "$f")"
      case "$base" in SHA256SUMS|SHA256SUMS.sigstore.json) continue ;; esac
      printf '%s\n' "${names[@]}" | grep -qxF "$base" || fail "not listed in SHA256SUMS: $base"
    done
  fi
  echo "checksums: $listed files match SHA256SUMS"
}

verify_image() {
  [[ "$IMAGE" == *@sha256:* ]] || fail "--image must name a digest (…@sha256:…): a tag can move"
  [[ -x "$COSIGN" ]] || fail "cosign is required to verify an image"
  local args=()
  [[ "$INSECURE" -eq 0 ]] || args+=(--allow-insecure-registry --allow-http-registry)
  if [[ -n "$KEY" ]]; then
    args+=(--key "$KEY" --insecure-ignore-tlog=true)
  else
    args+=(--certificate-identity-regexp "$IDENTITY_RE" --certificate-oidc-issuer "$ISSUER")
  fi
  "$COSIGN" verify "${args[@]}" "$IMAGE" >/dev/null || fail "the image signature does not verify: $IMAGE"
  echo "image: signature verified ($IMAGE)"
  "$COSIGN" verify-attestation --type cyclonedx "${args[@]}" "$IMAGE" >/dev/null \
    || fail "the SBOM attestation does not verify: $IMAGE"
  echo "image: CycloneDX SBOM attestation verified"
}

[[ -z "$DIR" ]] || verify_dir
[[ -z "$IMAGE" ]] || verify_image
